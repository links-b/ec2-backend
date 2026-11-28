# Tokyo EC2 backend

This service computes and serves 30-minute environmental snapshots for the Tokyo region. The API also delivers PLATEAU meshes and footprints, OpenStreetMap vector tiles, place search, and pedestrian routes. An AWS bake worker produces precomputed building and ground lighting for iOS. [Current production checkpoints](docs/production-goals.md) · [iOS API reference](docs/api.md)

## Production architecture

```mermaid
flowchart LR
    Client["iOS and CLI clients"]
    GitHub["GitHub Actions<br/>protected main, locked uv release"]
    Sources["Open-Meteo JMA MSM<br/>NOAA Himawari public archive<br/>Hugging Face history"]

    subgraph AWS["AWS Tokyo region"]
        OIDC["IAM / STS<br/>GitHub OIDC"]
        SSM["Systems Manager<br/>role-specific deployment documents"]
        Releases["Private S3<br/>checksummed application releases"]
        Inputs["Private S3<br/>weather, historical input and static assets"]
        Frames["Private S3<br/>complete raster archives"]
        Lighting["Private S3<br/>immutable lighting releases and current pointer"]

        subgraph VPC["Application VPC"]
            Edge["Public ALB<br/>HTTPS mTLS Verify, WAF, IPv4 allowlist"]
            Collector["t3.medium collector<br/>egress subnet, no inbound rules"]
            Gateway["S3 Gateway Endpoint<br/>TLS with role-scoped access"]

            subgraph Private["Private subnet"]
                Serve["c7i.large API<br/>verified mirror and static indexes, 150 GiB gp3"]
                Compute["c6a.32xlarge compute<br/>30-minute grid, CPU CFD, 2 TiB gp3"]
                Baker["c7i.24xlarge bake worker<br/>building and ground lightmaps"]
            end
        end

        Inputs --- Gateway
        Frames --- Gateway
        Lighting --- Gateway
        Releases --- Gateway
    end

    Client -->|HTTPS with client identity| Edge
    Edge -->|SG-restricted VPC port 8765| Serve
    Collector -->|Outbound HTTPS requests| Sources
    Collector -->|HTTPS and SigV4 input uploads| Inputs
    Compute <-->|Read inputs and publish verified frames| Gateway
    Serve -->|Read and verify archives and asset releases| Gateway
    Baker <-->|Read inputs and publish versioned lighting| Gateway
    GitHub -->|OIDC token| OIDC
    OIDC -->|Short-lived role| SSM
    OIDC -->|Authorized artifact upload| Releases
    SSM -.->|Compute units| Compute
    SSM -.->|API and mirror units| Serve
    SSM -.->|Collector units| Collector
    SSM -.->|Managed administration| Baker
```

- The ALB keeps the existing client hostname and verifies client certificates before accepting API traffic. WAF and the IPv4 allowlist apply at the edge. The target accepts only ALB security-group traffic on its VPC HTTP port. The current hostname, `regional-api.test`, requires managed DNS resolution, trust in the configured server CA, a client identity, and allowlisted egress. [Client enrollment and networking](docs/api.md#connection-and-client-authentication)
- The collector is an outbound-only role in an Internet-routed subnet. It prepares JMA MSM and Himawari inputs and stages available historical frames from Hugging Face. The compute, API, and bake roles have private addresses and use role-restricted S3 access. Systems Manager is the AWS administration channel. [Source collector runbook](infra/collector/README.md)
- Compute publishes the 36 checked shards for a slot before publishing its index. The API host verifies the S3 mirror before exposing the slot, retaining the completed 48-slot window through rollover. Each raster shard uses independent 256 × 256 Zstandard blocks. [Raster storage](docs/ec2-regional-storage.md) · [Compute and API split](infra/split/README.md)
- The baker publishes immutable, SHA-256-addressed releases and then writes the mutable `incoming/static/lighting/current.json` pointer using an AWS SigV4-authenticated S3 request. The API host verifies the manifest and files before atomically selecting the new lighting release. Baked slots advertise independent coverage and texture versions. [Lighting release checkpoints](docs/production-goals.md)
- A merge to protected `main` triggers the GitHub deployments. OIDC grants short-lived AWS roles to upload the locked releases and invoke the designated Systems Manager documents. Compute and API hosts verify the release digest, install from offline wheels with `uv`, and restart their own units. The collector uses a separately scoped release role and deployment document. [Compute and API deployment](docs/deploy.md) · [Collector deployment](infra/collector/README.md)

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
