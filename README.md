# Tokyo EC2 backend

This service computes and serves 30-minute environmental snapshots for the Tokyo region. The API also delivers PLATEAU meshes and footprints, OpenStreetMap vector tiles, place search, and pedestrian routes. An AWS bake worker produces precomputed building and ground lighting for iOS. [Current production checkpoints](docs/production-goals.md) · [iOS API reference](docs/api.md)

## Production architecture

### Service / data plane

Solid lines show client traffic and data movement. Dotted lines attach managed protections to the ALB.

```mermaid
flowchart LR
    Client["iOS and CLI clients"]
    Sources["Open-Meteo JMA MSM<br/>NOAA Himawari<br/>Hugging Face history"]

    subgraph Region["AWS Tokyo region"]
        Shield["AWS Shield Standard<br/>automatic L3/L4 DDoS protection"]
        WebACL["Regional AWS WAF web ACL<br/>L7 per-source-IP rate rule"]

        subgraph VPC["Application VPC"]
            Edge["Internet-facing Application Load Balancer<br/>security group limits HTTPS 443 to allowlisted IPv4 CIDRs<br/>HTTPS listener verifies mTLS using its trust store"]
            Collector["t3.medium source collector<br/>Internet-routed subnet, HTTPS egress only"]

            subgraph Private["Private subnet"]
                Serve["c7i.large API target<br/>target security group accepts only ALB SG on TCP 8765<br/>raster mirror and static assets, 150 GiB gp3"]
                Compute["c6a.32xlarge compute<br/>30-minute raster and CFD, 2 TiB gp3"]
                Baker["c7i.24xlarge lighting bake<br/>building and ground lightmaps"]
            end
            Gateway["S3 Gateway Endpoint"]
        end

        subgraph Data["Private S3 data"]
            Inputs["Ingest prefixes<br/>weather, history and static maps"]
            Frames["Raster archive<br/>checked shards, index last"]
            Lighting["Lighting ingest prefix<br/>versioned assets and current data pointer"]
        end

        Shield -.->|Managed perimeter protection| Edge
        WebACL -.->|Regional Web ACL association| Edge
        Gateway --- Inputs
        Gateway --- Frames
        Gateway --- Lighting
    end

    Client <-->|HTTPS 443 · request and response| Edge
    Edge <-->|VPC HTTP 8765 · request and response| Serve
    Collector -->|Outbound HTTPS requests| Sources
    Collector -->|HTTPS and SigV4 input uploads| Inputs
    Compute <-->|Read inputs and publish completed frames| Gateway
    Serve -->|Read and verify frames and assets| Gateway
    Baker <-->|Read inputs and publish baked textures| Gateway
```

- AWS Shield Standard automatically protects the AWS application perimeter against common network and transport-layer DDoS attacks. The regional AWS WAF web ACL is associated with the ALB and evaluates HTTP requests at layer 7. The deployed rate rule is configured for 100 requests per source IP in a 60-second evaluation window, with a 429 response on block. [AWS Shield Standard](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-standard-summary.html) · [WAF association](https://docs.aws.amazon.com/waf/latest/developerguide/web-acl-associating-aws-resource.html) · [WAF rate rule](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-statement-type-rate-based-high-level-settings.html)
- The ALB ingress security group limits TCP 443 to the configured source IPv4 range. The HTTPS listener validates the enrolled client certificate against its trust store. Its target group uses HTTP on TCP 8765, with ingress restricted to the ALB security group. The existing `regional-api.test` hostname requires managed DNS, server CA trust, a client certificate, and allowlisted egress. [ALB mutual TLS](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html) · [ALB security groups](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-update-security-groups.html) · [iOS enrollment](docs/api.md#connection-and-client-authentication)
- Compute, API, and bake access S3 using TLS through the VPC gateway endpoint and their own IAM roles. Compute writes the checked shards before publishing each slot's index. The API verifies each mirror before making it visible and retains the complete 48-slot window during rollover. [Amazon S3 gateway endpoints](https://docs.aws.amazon.com/vpc/latest/privatelink/vpc-endpoints-s3.html) · [Raster storage](docs/ec2-regional-storage.md) · [Compute and API split](infra/split/README.md)
- The baker publishes immutable, SHA-256-addressed assets and then writes `incoming/static/lighting/current.json` using an AWS SigV4-authenticated request. The API verifies the manifest and files before atomically selecting the new lighting data release. [Production checkpoints](docs/production-goals.md)

#### API request and response

```mermaid
sequenceDiagram
    participant Client as iOS URLSession or CLI curl
    participant ALB as Internet-facing ALB
    participant API as Private API on TCP 8765
    participant Data as Local EBS files and SQLite indexes
    Client->>ALB: Begin TLS on 443
    ALB-->>Client: Present server certificate and request a client certificate
    Client->>ALB: Present enrolled client certificate and prove key possession
    alt Client certificate rejected
        ALB-->>Client: TLS handshake failure before HTTP
    else Client certificate verified
        ALB-->>Client: TLS established
        Client->>ALB: HTTPS GET /v1/...
        Note over ALB: Associated regional AWS WAF evaluates the HTTP request
        alt WAF rate limit reached
            ALB-->>Client: HTTP 429 over HTTPS
        else WAF allows request
            ALB->>API: Internal HTTP GET on TCP 8765
            API->>Data: Read published raster, map, asset, or route data
            Data-->>API: File bytes or index records
            API-->>ALB: HTTP status, headers, and encoded payload
            ALB-->>Client: HTTPS response with status, headers, and payload
        end
    end
```

The same HTTPS entry point delivers `application/zstd` for `/v1/region`, `application/geo+json` for `/v1/routes/walking`, and `image/ktx2` for the default `/v1/lighting/texture` format. Background S3 sync and installation update the local files independently of request handling. [Client API reference](docs/api.md)

### Deploy / control plane

```mermaid
flowchart LR
    GitHub["Protected main branch<br/>GitHub Actions"]

    subgraph AWS["AWS Tokyo region"]
        STS["AWS STS and IAM<br/>validated GitHub OIDC token, short-lived role credentials"]
        BackendRole["Compute and API deployment role"]
        CollectorRole["Separate collector deployment role"]
        ReleaseStore["Private S3 release store<br/>versioned artifact, SHA-256 verification"]
        BackendCmd["SSM Run Command<br/>fixed backend document and two approved instances"]
        CollectorCmd["SSM Run Command<br/>TokyoCollectorDeploy and exact collector instance"]
        BakePointer["S3 bake release pointer<br/>deployment/bake-current.json, release ID and SHA-256"]
        Wake["EventBridge Scheduler<br/>scoped EC2 StartInstances"]
        Backend["Private compute and API<br/>verify package and restart role-specific units"]
        Collector["Source collector<br/>verify package and restart source units"]
        Baker["Private bake worker<br/>scheduled job adopts verified release"]
    end

    GitHub -->|OIDC web identity| STS
    STS --> BackendRole
    STS --> CollectorRole
    BackendRole -->|Upload backend release| ReleaseStore
    CollectorRole -->|Upload collector release| ReleaseStore
    BackendRole -->|Then submit release ID and SHA-256| BackendCmd
    CollectorRole -->|Then submit release ID and SHA-256| CollectorCmd
    BackendCmd -.->|Through SSM Agent| Backend
    CollectorCmd -.->|Through SSM Agent| Collector
    Backend -->|Read artifact with instance role| ReleaseStore
    Collector -->|Read artifact with instance role| ReleaseStore
    BackendRole -->|Promote after both deploys succeed| BakePointer
    Wake -.->|Start the approved bake instance| Baker
    Baker -->|Read pointer and verify package on scheduled wake| BakePointer
    Baker -->|Read artifact with instance role| ReleaseStore
```

- GitHub Actions deploy from protected `main`. AWS STS exchanges the OIDC token for temporary credentials under tightly scoped publisher roles. Each workflow uploads the release first, then supplies its identifier and SHA-256 to a fixed SSM document restricted to its own instance targets. The managed installers verify the downloaded release before activation. [AWS STS web identity](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRoleWithWebIdentity.html) · [Scoped Run Command](https://docs.aws.amazon.com/systems-manager/latest/userguide/run-command-setting-up.html) · [Compute and API deployment](docs/deploy.md) · [Collector deployment](infra/collector/README.md)
- SSM Agent initiates management traffic over outbound HTTPS to VPC interface endpoints. The only Internet-facing service listener is the ALB on 443. Compute and bake lifecycle actions use the EC2 control plane, and their instances have private addresses. [Systems Manager VPC endpoints](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html)
- The bake release pointer selects the application build for the worker. EventBridge Scheduler starts that exact instance at 13:03 JST. The scheduled bake reads the promoted release identifier and verifies its SHA-256 before use. The published lighting data uses the separate pointer in the service diagram. [EventBridge Scheduler universal targets](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-universal.html)

Production ingestion, compute, storage, and serving run on AWS. The parent workspace contains the viewer and the `ec2-backend/` Git submodule.

## Environmental output

The 300 km × 300 km raster uses a 1 m cell spacing for delivery and a coarser atmospheric model where appropriate. `uv` is relative clear-sky UV reach with modeled cloud and urban occlusion. `solar` is modeled direct shortwave on a horizontal surface under the supplied weather inputs. `wind` is signed vertical air velocity 10 m above modeled ground. The PLATEAU urban CFD surface uses an 8 m solve grid, and the wider regional model uses 20 km JMA MSM horizontal forcing. Earlier slots can contain the prior JMA diagnostics. [Raster meanings and coverage](docs/api.md#layer-meanings-and-coverage) · [Urban wind](docs/cfd-wind.md) · [Regional wind](docs/cfd-regional-wind.md)

The lighting textures contain tone-mapped appearance with direct sun, shadows, and diffuse reflection. Use the numerical raster layers for exposure comparisons. The API provides no pavement temperature, UV dose, or individual safety assessment. [Client display guidance](docs/api.md#displaying-route-conditions)

## Development

Use `uv` with the checked-in lockfile. The production release contains the reviewed backend code and offline wheels. Large datasets, generated assets, keys and certificates belong outside Git.

```sh
uv sync --locked --extra collector
PYTHONPATH=scripts uv run --no-sync python -m unittest discover -s tests
uv run --no-sync python -m unittest discover -s infra/deploy
```

See [AGENTS.md](AGENTS.md) for repository workflow and [the production checklist](docs/production-goals.md) for live verification.
