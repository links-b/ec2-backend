#!/usr/bin/env bash
set -euo pipefail
output=$(realpath -m "$1")
cd "$(dirname "$0")/../.."
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
uv export --locked --no-dev --no-emit-project --no-header --format requirements-txt -o "$scratch/all.txt" --quiet
python3 - "$scratch" <<'PY'
from pathlib import Path
import re
import sys

scratch = Path(sys.argv[1])
blocks = [block for block in re.split(r"\n(?=\S)", (scratch / "all.txt").read_text()) if block.startswith("numpy==")]
if len(blocks) != 1:
    raise SystemExit("Expected one locked NumPy requirement")
(scratch / "numpy.txt").write_text(blocks[0] + "\n")
PY
python3 -m pip --isolated install --quiet --no-deps --no-compile --index-url https://pypi.org/simple --require-hashes \
    --only-binary=:all: --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 \
    --python-version 3.12 --implementation cp --abi cp312 --target "$scratch/lambda" -r "$scratch/numpy.txt"
for module in ec2_cfd_lambda ec2_cfd_patch ec2_cfd ec2_grid ec2_geo geo_origin; do
    cp "scripts/$module.py" "$scratch/lambda/"
done
python3 - "$scratch/lambda" "$output" <<'PY'
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

root, output = map(Path, sys.argv[1:])
with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
    for file in sorted(root.rglob("*")):
        if file.is_file():
            info = ZipInfo(file.relative_to(root).as_posix())
            info.external_attr = 0o644 << 16
            archive.writestr(info, file.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=6)
PY
