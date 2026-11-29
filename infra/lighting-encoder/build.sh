#!/usr/bin/env bash
set -euo pipefail
ktx_archive=$(realpath "$1")
output=$(realpath -m "$2")
cd "$(dirname "$0")/../.."
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
printf 'a8781bad05f9624edbf910b7f258cd0a4ba7d3e63b49ecc0a0ab440bf6a0a245  %s\n' "$ktx_archive" | sha256sum -c
mkdir -p "$scratch/lambda/ktx/bin" "$scratch/lambda/ktx/lib"
root=KTX-Software-4.4.2-Linux-x86_64
tar -xOf "$ktx_archive" "$root/bin/ktx" >"$scratch/lambda/ktx/bin/ktx"
tar -xOf "$ktx_archive" "$root/lib/libktx.so.4.4.2" >"$scratch/lambda/ktx/lib/libktx.so.4"
chmod 0755 "$scratch/lambda/ktx/bin/ktx"
uv export --locked --no-dev --no-emit-project --no-header --format requirements-txt -o "$scratch/all.txt" --quiet
python3 - "$scratch" <<'PY'
from pathlib import Path
import re
import sys
base = Path(sys.argv[1])
text = (base / "all.txt").read_text()
blocks = [item for item in re.split(r"\n(?=\S)", text) if item.startswith(("numpy==", "zstandard=="))]
if len(blocks) != 2:
    raise SystemExit("Expected one locked requirement per encoder dependency")
(base / "encoder.txt").write_text("\n".join(blocks) + "\n")
PY
python3 -m pip --isolated install --quiet --no-deps --no-compile --index-url https://pypi.org/simple --require-hashes \
    --only-binary=:all: --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 \
    --python-version 3.12 --implementation cp --abi cp312 --target "$scratch/lambda" -r "$scratch/encoder.txt"
for module in ec2_encode_worker ec2_encode_lightmap ec2_format ec2_geo ec2_grid ec2_map_data \
              ec2_prepare_lightmap ec2_prepare_map_data geo_origin; do
    cp "scripts/$module.py" "$scratch/lambda/"
done
python3 - "$scratch/lambda" "$output" <<'PY'
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
root, out = map(Path, sys.argv[1:])
with ZipFile(out, "w", compresslevel=6) as archive:
    files = [file for file in sorted(root.rglob("*")) if file.is_file()]
    if sum(file.stat().st_size for file in files) >= 250 * 1024**2:
        raise SystemExit("Lambda expanded bundle exceeds deployment limits")
    for file in files:
        info = ZipInfo(file.relative_to(root).as_posix())
        info.external_attr = (0o755 if file.name == "ktx" else 0o644) << 16
        archive.writestr(info, file.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=6)
PY
