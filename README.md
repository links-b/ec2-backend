# Tokyo EC2 backend

This service computes and serves 30-minute environmental snapshots for the Tokyo region. The API also delivers PLATEAU meshes and footprints, OpenStreetMap vector tiles, place search, and pedestrian routes. A dedicated EC2 worker computes building and ground lightmaps, and a private Lambda queue encodes the textures. The API also accepts opt-in aggregate telemetry through the existing mTLS host. [Current production checkpoints](docs/production-goals.md) · [iOS API reference](docs/api.md)

## Production architecture

### Service / data plane

Double-ended arrows show client requests and responses. Dotted lines attach managed protections to the ALB. Purple lines show the Lambda request and data paths. Green lines show the private telemetry write path.

[![Service and data plane showing two-way iOS and CLI traffic through the ALB to EC2 or Lambda, with the private S3 archive, asset packs, Amazon Location Service Places V2 search, a private landmark ranking relay to Amazon Bedrock, and Aurora DSQL telemetry](docs/diagrams/aws-service-data.png)](docs/diagrams/aws-service-data.png)

- AWS Shield Standard automatically protects the AWS application perimeter against common network and transport-layer DDoS attacks. The regional AWS WAF web ACL applies independent 60-second per-IP rate limits for map and lighting assets and for other requests, including walking routes and place search. The default thresholds are 480 asset requests and 100 other requests. Approved shared IPv4 egress has thresholds of 4,800 asset requests and 1,200 other requests. WAF returns HTTP 429 when it blocks a request. [AWS Shield Standard](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-standard-summary.html) · [WAF association](https://docs.aws.amazon.com/waf/latest/developerguide/web-acl-associating-aws-resource.html) · [WAF rate rule](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-statement-type-rate-based-high-level-settings.html)
- The ALB ingress security group accepts TCP 443 from any IPv4 address. The HTTPS listener validates the enrolled client certificate against its trust store. Its target group uses HTTP on TCP 8765, with ingress restricted to the ALB security group. The API uses the load balancer’s publicly resolvable AWS hostname. Clients need to trust the private server CA, and present a client certificate. [ALB mutual TLS](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html) · [ALB security groups](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-update-security-groups.html) · [iOS enrollment](docs/api.md#connection-and-client-authentication)
- Compute, API, and bake access S3 using TLS through the VPC gateway endpoint and their own IAM roles. Compute writes the checked shards before publishing each slot's index. The API verifies each mirror before making it visible and retains the complete 48-slot window during rollover. [Amazon S3 gateway endpoints](https://docs.aws.amazon.com/vpc/latest/privatelink/vpc-endpoints-s3.html) · [Raster storage](docs/ec2-regional-storage.md) · [Compute and API split](infra/split/README.md)
- The ALB invokes the same Lambda alias for five metadata GETs (`/v1/grid`, `/v1/osm/tiles`, `/v1/plateau/tiles`, `/v1/snapshots`, and `/v1/snapshot`) and for PLATEAU footprints and explicit overview meshes (`/v1/plateau/buildings` and `/v1/plateau/mesh?lod=overview`). The serving host publishes private S3 catalog data and immutable asset packs through the S3 gateway endpoint. Lambda uses the shared regional concurrency pool, reads catalogs and bounded asset ranges with a read-only role, and writes logs to CloudWatch. Full meshes, raster windows, OSM vector tile bodies, and walking routes continue on EC2. [Catalog and asset deployment](infra/catalog-lambda/README.md) · [Lambda targets on ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html)
- Walking exploration computes routes on the serving EC2. It can rank verified OSM landmarks through the private Tokyo Lambda relay and US Amazon Bedrock. [Relay infrastructure](infra/bedrock-landmarks/README.md)
- The ALB sends `GET /v1/places/search` to Lambda. Lambda calls Amazon Location Service Places V2 for name, address, and nearby category searches. [Search API](docs/api.md#get-v1placessearch) · [AWS Architecture Icons](https://aws.amazon.com/architecture/icons/)
- The ALB forwards the exact `POST /v1/telemetry` to the same private EC2 API. After explicit consent and validation, the asynchronous writer sends independent daily counters for 2 km cells to Aurora DSQL via a cluster-specific PrivateLink endpoint. The writer authenticates with its scoped IAM role and TLS hostname verification. The database retains 30 Japan-local calendar days. [Client contract](docs/api.md#optional-location-and-route-search-telemetry) · [Telemetry operations](infra/telemetry/README.md)
- The baker publishes immutable, SHA-256-addressed assets and then writes `incoming/static/lighting/current.json` using an AWS SigV4-authenticated request. The API verifies the manifest and files before atomically selecting the new lighting data release. [Production checkpoints](docs/production-goals.md)

EC2 runs the numerical models for CFD pressure projection, UV, shortwave radiation, and PRT lighting. After computing the lightmaps, the bake EC2 submits one encoding job per tile to the private queue and publishes the slot after verifying every result. The encoding path runs independently of API traffic. The production texture queue caps itself at 48 concurrent executions in the shared regional pool. The rollout had 110 unreserved slots, leaving 62 for other functions at maximum encoder load. Check the production checklist for the latest published data revision. [Lighting encoder deployment](infra/lighting-encoder/README.md)

[![Private lighting encoding through the S3 gateway, SQS tile queue and Lambda, followed by complete slot publication](docs/diagrams/aws-lighting-encoding.png)](docs/diagrams/aws-lighting-encoding.png)

#### API request and response

1. iOS uses URLSession and CLI users use curl. Each opens HTTPS on port 443 and presents its enrolled client certificate when the ALB requests it. A failed mTLS check ends the TLS handshake before the HTTP exchange.
2. The regional AWS WAF evaluates HTTP requests at the ALB. Each request counts toward either the asset or the general per-IP threshold and returns HTTP 429 if blocked.
3. The ALB invokes Lambda for place search and the selected metadata and PLATEAU asset requests. For the remaining API paths, the ALB forwards the request by internal HTTP on port 8765 to the private EC2 API, which reads raster packs, local assets, and SQLite indexes from EBS.
4. The selected target returns HTTP status, headers, and payload through the ALB to the original client over HTTPS.

The same HTTPS entry point delivers `application/zstd` for `/v1/region`, `application/geo+json` for `/v1/routes/walking`, and `image/ktx2` for the default `/v1/lighting/texture` format. Background S3 sync and installation update the local files independently of request handling. [Client API reference](docs/api.md)

### Deploy / control plane

[![Deployment and control plane showing protected-main OIDC, scoped SSM commands, checksummed S3 releases, the Lambda alias promotion, the scheduled bake worker wake, and separately managed CloudFormation stacks](docs/diagrams/aws-deploy-control.png)](docs/diagrams/aws-deploy-control.png)

- GitHub Actions deploy from protected `main`. AWS STS exchanges the OIDC token for temporary credentials under tightly scoped publisher roles. The EC2 workflows upload their releases first, then supply the identifier and SHA-256 to a fixed SSM document restricted to the corresponding instances. The managed installers verify the downloaded release before activation. [AWS STS web identity](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRoleWithWebIdentity.html) · [Scoped Run Command](https://docs.aws.amazon.com/systems-manager/latest/userguide/run-command-setting-up.html) · [Compute and API deployment](docs/deploy.md) · [Collector deployment](infra/collector/README.md)
- The separate Lambda publisher role can update only the designated function and alias. Its protected-main workflow uploads the ZIP, probes candidate metadata and asset responses, publishes the passing version using the ZIP SHA-256, and moves the `live` alias. [Catalog Lambda deployment](infra/catalog-lambda/README.md)
- The operator applies separate CloudFormation stacks for the lighting encoder and the Aurora DSQL connection and telemetry listener rule. Stack parameters and updates follow the operator rollout separately from application deployment. [Infrastructure rollout](docs/deploy.md#encoder-and-telemetry-rollout)
- SSM Agent initiates management traffic over outbound HTTPS to VPC interface endpoints. The only Internet-facing service listener is the ALB on 443. Compute and bake lifecycle actions use the EC2 control plane, and their instances have private addresses. [Systems Manager VPC endpoints](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html)
- The bake release pointer selects the application build for the worker. EventBridge Scheduler starts that exact instance at 13:03 JST. The scheduled bake reads the promoted release identifier and verifies its SHA-256 before use. The published lighting data uses the separate pointer in the service diagram. [EventBridge Scheduler universal targets](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-universal.html)

Production ingestion, compute, storage, and serving run on AWS. The parent workspace contains the viewer and the `ec2-backend/` Git submodule.

## Environmental output

The 300 km × 300 km raster uses a 1 m cell spacing for delivery and a coarser atmospheric model where appropriate. `uv` is relative clear-sky UV reach with modeled cloud and urban occlusion. `solar` is modeled direct shortwave on a horizontal surface under the supplied weather inputs. `wind` is signed vertical air velocity 10 m above modeled ground. The PLATEAU urban CFD surface uses an 8 m solve grid, and the wider regional model uses 20 km JMA MSM horizontal forcing. Earlier slots can contain the prior JMA diagnostics. [Raster meanings and coverage](docs/api.md#layer-meanings-and-coverage) · [Urban wind](docs/cfd-wind.md) · [Regional wind](docs/cfd-regional-wind.md)

The lighting textures contain tone-mapped appearance with direct sun, shadows, and diffuse reflection. Use the numerical raster layers for exposure comparisons. The API provides no pavement temperature, UV dose, or individual safety assessment. [Client display guidance](docs/api.md#displaying-route-conditions)

## Development

Use `uv` with the checked-in lockfile. The production release contains the reviewed backend code and offline wheels. Large datasets, generated assets, keys and certificates belong outside Git.

```sh
uv sync --locked --extra collector --extra lighting --group ci
PYTHONPATH=scripts uv run --no-sync python -m unittest discover -s tests
uv run --no-sync python -m unittest discover -s infra/deploy
```

To regenerate the architecture PNGs, put Graphviz `dot` on your PATH and install the DejaVu Sans font.

```sh
uv run --locked --script docs/diagrams/render.py
```

The [locked renderer](docs/diagrams/render.py) uses Python Diagrams and the packaged AWS architecture icons. [Diagrams](https://diagrams.mingrammer.com/docs/guides/diagram) · [AWS architecture icons](https://aws.amazon.com/architecture/icons/)

See [AGENTS.md](AGENTS.md) for repository workflow and [the production checklist](docs/production-goals.md) for live verification.
