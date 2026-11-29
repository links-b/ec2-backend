# Near-ground vertical wind

The `wind` layer stores upward-positive velocity at 10 m above the modeled ground, in signed 16-bit little-endian millimeters per second. `-32768` identifies cells occupied by a building or carrying an existing missing-data value. The archive and API retain the 1 m delivery grid and 256 × 256 Zstandard blocks. The flow uses 8 m cubic cells and is sampled onto the delivery grid.

The CPU worker rasterizes heights from PLATEAU LOD1 roof triangles with Warp. It uses 1,024 m cores, 192 m of surrounding flow on every side, and an open top at least 64 m above the tallest included roof. JMA MSM supplies each patch's incoming wind components, interpolated in space and time. The solver advances horizontal and vertical velocity with explicit advection and diffusion and projects face fluxes onto a divergence-free field. Ground and building faces block normal flow. Neighboring patches blend across a 128 m seam. Each slot starts from the forecast and runs 10 steps by default.

This method resolves building-induced updrafts and downdrafts over the available Tokyo PLATEAU mesh. The surrounding domain uses the [regional terrain-following model](cfd-regional-wind.md) for newly computed slots. The urban mesh uses a flat ground datum. Both models use neutral flow and need field validation.

Patch solves retry the pressure projection with a larger iteration budget if continuity falls outside tolerance. The original diagnosed wind remains available under patches that still fail. On a successful build, the `wind_model` index metadata reports the method, solve spacing, reference altitude, and the number of planned, solved, and failed patches. Candidate patches without buildings are included in the planned count.

For a single-tile comparison from the EC2 runtime directory, run the following. This writes a validation file outside the live snapshots.

```sh
release=/opt/tokyo-ec2-backend/current
uv run --no-sync --project "$release" python "$release/scripts/ec2_cfd_tile.py" \
  --weather inputs/jma-msm.npz --time 2026-11-28T12:00:00+09:00 \
  --output validation/cfd-tokyo-center.npz
```

On the 128-vCPU EC2 host, this 1,024 × 1,024 m check used four PLATEAU mesh files and actual JMA MSM forcing. At noon JST on November 28, 2026, the 10 m output ranged from −243 to +293 mm/s in air, with 389 distinct values. The pressure residual fell from 0.04815 to 0.00000404 s⁻¹ RMS. The solver took 3.70 seconds, and cold Warp setup and geometry rasterization took 2.45 seconds.

A cold full sweep of the same forecast on 64 workers took 10 minutes 38 seconds. It solved 692 patches and found no buildings in the other three planned patches. Air at 10 m ranged from −402 to +796 mm/s across the solved patches. The 64 workers kept an average of 62.7 logical CPUs busy on the 64-core, 128-thread instance. Warm-starting the pressure projection reduced iteration counts by 35–42% in representative tiles, with at most 1 mm/s change at the original convergence tolerance.

## Lambda patch processing

An optional private S3 and SQS path offloads the same pressure solver for a
bounded subset of patches while EC2 solves the rest. The EC2 coordinator
verifies results and locally solves missing or rejected patches. The output
grid, blending and wind layer encoding follow the same code path. See the
[CFD Lambda rollout and capacity checks](../infra/cfd-lambda/README.md).
