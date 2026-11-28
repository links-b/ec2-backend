# Production goals and checkpoints

Last verified on **2026-11-29 JST**. The checklist distinguishes checks completed on AWS from open release and handover work. Each new checkpoint should name the environment, the API or AWS observation, its UTC or JST timestamp, and the release or data revision when known.

## Verified

- [x] **Split AWS compute and serving.** The `c6a.32xlarge` raster worker and `c7i.large` API host are running with private addresses. The API target has ALB-only ingress. The old API unit and compute port 8765 were retired after cutover. The data path uses TLS through the private S3 Gateway Endpoint with separate publisher and reader IAM permissions. The hosts were `Online` in Systems Manager at 00:10 JST. [Data flow and rollback](../infra/split/README.md)
- [x] **Restore 48 real raster slots through the edge.** Authenticated `GET /v1/snapshots` returned 48 consecutive 30-minute slots at both 00:10 and 00:14 JST. After rollover the visible window was `20261127T153000Z` through `20261128T150000Z`. A 512 × 512 wind region decoded at both ends. mTLS rejects a connection without an enrolled client certificate. [Client API](api.md)
- [x] **Automate production deploys.** Changes reach protected `main` by pull request. The GitHub OIDC workflow applies offline `uv` releases to compute and serving through the fixed Systems Manager document and checks service health. [Deploy and rollback](deploy.md)
- [x] **Serve the map and route contract on the same hostname.** The production API supports environmental point sampling, PLATEAU mesh/footprint data, OSM vector tiles and OSM-backed search and walking. At 00:10 JST, the authenticated documented walk between Marunouchi and Hibiya returned a 913.2 m GeoJSON route. The existing server certificate for `regional-api.test` was renewed through 2027-02-06 JST. [Map and walking API](api.md#building-meshes)
- [x] **Verify the CFD models against real forcing.** Urban PLATEAU and regional terrain-following pressure projection produced signed updrafts and downdrafts on model runs using real JMA inputs. Urban and regional spacing and neutral-flow scope are documented. [Urban evidence](cfd-wind.md) · [Regional evidence](cfd-regional-wind.md)
- [x] **Verify a live CFD slot through the edge.** Urban CFD solved 692 of 695 planned patches in 437.47 seconds for `20261128T150000Z`. The complete raster was archived in 847.82 seconds and available through mTLS by 00:14:44 JST. A 512 × 512 Tokyo Station window contained 466 distinct valid values from −256 to +578 mm/s, with `X-Raster-Wind-Model: nested-finite-volume-pressure-projection`.
- [x] **Complete the all-AWS ingestion handover.** The egress-only `t3.medium` collector published its first real JMA MSM grid at 00:12:13 JST and produced a 440 × 440 Himawari texture. Compute ingested both AWS-produced inputs. The AWS weather and history units were active after cutover, and the former local units were disabled. [Collector deployment and cutover](../infra/collector/README.md)
- [x] **Publish the first lighting tile through the production edge.** At 00:19:35 JST the existing mTLS hostname served the Tokyo Station tile `53394611` from the private `c7i.large` API host. Slot `20261128T040000Z` used Himawari from 13:00 JST on November 28, with 16 samples per texel and up to 20 bounces. The building payload was 1,293,723 bytes in ASTC KTX2 and 2,440,499 bytes in PNG. The ground payload was 32,540 bytes in KTX2 and 119,205 bytes in PNG. The checks covered GLB `TEXCOORD_1`, matching atlas revisions and HTTP 304 on ETag revalidation. [Lighting API](api.md#baked-lighting-textures)
- [x] **Merge input and archive hardening.** The continuity change merged after 51 application tests passed. It validates weather before activation and preserves a complete raster window during gaps. Track production activation separately because compute deployments can queue. [Continuity PR #15](https://github.com/links-b/ec2-backend/pull/15)

## In progress

- [ ] **Observe the live CFD cadence.** Check subsequent half-hour publications and record computation time and available-slot continuity through daylight and night. Historical diagnostics roll out of the 24-hour window as newly solved slots become available.
- [ ] **Verify iOS playback.** The network and asset checks passed. Rendering on an iOS device remains unverified for both ASTC and PNG.
- [ ] **Complete and publish the 672-tile AWS lighting batch.** At 00:19 JST the private 96-vCPU `c7i.24xlarge` bake worker had completed 81 tiles. Record final coverage, neighboring ground tile continuity, bake time and storage after publication. Evaluate periodic lighting publication separately from the 30-minute raster cadence.

## Updating this checklist

1. Record a fresh AWS or mTLS observation for the relevant service. For data, use an actual slot, tile, or source timestamp and the units where applicable.
2. Move a goal to **Verified** after the stated check passes. Keep partial evidence with any remaining separate milestone. Include useful runbook links and retain the date of observations.
3. Push the update on a signed branch and open or update a pull request against protected `main`. Keep private endpoint addresses, certificate material, signing keys, raw data and log dumps out of the repository.
