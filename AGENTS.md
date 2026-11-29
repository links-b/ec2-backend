# Tokyo EC2 backend

This repository owns the production raster and lighting workers, data sync, API, and the infrastructure for catalog delivery, texture encoding, and opt-in telemetry. It is also checked out as the `ec2-backend/` submodule of the viewer workspace. Keep backend changes in this repository and use a backend pull request targeting `main`. Update the parent gitlink after the backend revision is merged when the task includes that update.

## Development

- Use the Python version in `.python-version`, `uv`, and the checked-in `uv.lock`. Run commands from this repository root.
- Run `uv sync --locked --extra collector --extra lighting --group ci`, then `uv run --no-sync ruff check scripts tests infra` and `PYTHONPATH=scripts uv run --no-sync python -m unittest discover -s tests`. Deployment changes also need `uv run --no-sync python -m unittest discover -s infra/deploy`.
- The required `uv tests` job checks Python, shell, and workflow definitions. It installs the packaged runtime from its offline wheel archive and probes the HTTP service before the production deployment job can run.
- `scripts/` contains the archive worker, transport, and API. The API wire contract is in [docs/api.md](docs/api.md). Infrastructure is in `infra/`, production release automation is in `.github/workflows/`, and operator instructions are in [docs/deploy.md](docs/deploy.md).
- Architecture diagrams are generated from [docs/diagrams/render.py](docs/diagrams/render.py) with the locked Diagrams package and AWS icons. Refresh the applicable figures and prose together. Keep service data flow separate from deployment and control.
- Keep generated or downloaded datasets, raster frames, logs, certificate material and credentials outside Git. Tiny synthetic fixtures belong in tests where needed. Use real-data smoke checks separately and report the geographic bounds and timestamps checked.

## API and data

- Preserve the existing hostname and versioned API contracts. Update the English API guide in the same change as an endpoint, response shape, status, data meaning, or integration workflow change.
- Keep external geographic coordinates in WGS84 with explicit parameter names. GeoJSON positions are longitude then latitude. Keep the environment raster on its documented local metric grid, with row increasing south, column increasing east, and samples at cell centers. Preserve little-endian encoding and layer-specific missing values.
- Bound request parsing, decompression, storage reads, and route/search work. Use the final IPv4 address appended by the trusted ALB to scope asynchronous walking jobs, and keep direct backend access private. Keep location queries, place search text, client addresses, and keys out of logs.
- Keep CFD pressure projection, radiation, and PRT lighting on EC2. The batch Lambda accepts completed tile pixels for PNG and ASTC KTX2 encoding. Keep its event source capped and check available shared concurrency before increasing it. The catalog Lambda serves bounded, already-built data.
- Telemetry is opt-in. Reject exact positions and identifiers, convert reports to coarse independent counters, and connect to Aurora DSQL through PrivateLink with TLS hostname verification. Preserve the writer role’s narrow SQL grants and the independent ingestion limits. Use synthetic observations for probes and remove them before opening ingress.
- Publish complete frames atomically after validation. Preserve a complete rolling 48-slot view during a half-hour rollover while the current slot is computing or syncing. Separate compute and service duties, and use the private S3 endpoint with role-scoped permissions for data transfer.
- Distinguish source geometry, modeled estimates, and measured quantities. Do not present a shade or wind estimate as a medical assessment, pavement temperature, or guarantee of pedestrian accessibility. Preserve upstream data attribution and license notices.

## Production changes

Passing checks and a merge to protected `main` trigger production deployment through GitHub OIDC and Systems Manager. Keep one reproducible, offline `uv` release, retain rollback behavior, and verify the relevant instance role, unit health, and authenticated edge endpoint after changes. Use the existing deploy path for routine production changes. Deploy the encoder ZIP and its matching EC2 coordinator together on codec changes. Keep infrastructure and feature activation in their respective runbooks. Report a deployed release separately from an in-progress bake or a newly published data revision. Temporary probes and benchmarks should stay outside the production data path.
