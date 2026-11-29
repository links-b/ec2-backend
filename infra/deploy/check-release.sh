#!/usr/bin/env bash
set -euo pipefail

archive=$(realpath "$1")
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
cd "$scratch"
tar -xzf "$archive"
export UV_OFFLINE=1 UV_CACHE_DIR="$scratch/uv-cache" PYTHONNOUSERSITE=1 PYTHONPATH="$scratch/scripts"
uv venv --offline --python 3.11 "$scratch/.venv"
python="$scratch/.venv/bin/python"
install_profile() {
  uv pip sync --offline --no-index --link-mode copy --require-hashes --find-links "$scratch/wheels" \
    --python "$python" "$scratch/$1"
}
install_profile requirements.lock
"$python" - <<'PY'
from pathlib import Path

import ec2_cpu_archive
import ec2_frame_sync
import ec2_ingest
import ec2_region_api
from ec2_walking_native import ASTAR, EXPLORE

if ASTAR is None or EXPLORE is None:
    raise RuntimeError("The offline release is missing the Rust walking solver")

for module in (ec2_cpu_archive, ec2_frame_sync, ec2_ingest, ec2_region_api):
    if not Path(module.__file__).resolve().is_relative_to(Path.cwd()):
        raise RuntimeError(f"{module.__name__} was loaded outside the offline release")
PY
for suite in test_ec2_region_api.py test_ec2_service_resilience.py test_ec2_telemetry.py test_ec2_pedestrian.py test_ec2_pedestrian_contract.py test_ec2_walking_explore.py test_ec2_walk_bedrock.py; do
  test -f "$scratch/tests/$suite"
  "$python" -m unittest discover -s "$scratch/tests" -p "$suite"
done
install_profile requirements-lighting.lock
"$python" - <<'PY'
from pathlib import Path

import ec2_lightmap_prt
import ec2_run_lightmaps
import scipy
import warp
import xatlas
import zstandard

for module in (ec2_lightmap_prt, ec2_run_lightmaps, scipy, warp, xatlas, zstandard):
    if not Path(module.__file__).resolve().is_relative_to(Path.cwd()):
        raise RuntimeError(f"{module.__name__} was loaded outside the offline release")
PY
