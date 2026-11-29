#!/usr/bin/env bash
set -euo pipefail
wheel_dir=$1
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
compiler=1.75.0
if ! rustup run "$compiler" rustc --version >/dev/null 2>&1; then
  rustup toolchain install "$compiler" --profile minimal >&2
fi
rustup run "$compiler" rustc --edition 2021 --target x86_64-unknown-linux-gnu --crate-type cdylib \
  --remap-path-prefix "$PWD"=. -C opt-level=3 -C panic=abort -C strip=symbols \
  native/walking/search.rs -o "$scratch/search.so"
highest=$(objdump -T "$scratch/search.so" | sed -nE 's/.*\(GLIBC_([0-9.]+)\).*/\1/p' | sort -V | tail -1)
[[ -n "$highest" && "$(printf '%s\n' "$highest" 2.34 | sort -V | tail -1)" == 2.34 ]]
python3 - "$scratch/search.so" "$wheel_dir" <<'PY'
from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

binary, directory = map(Path, sys.argv[1:])
package = "tokyo_walking_native"
version = "1.1.0"
tag = "py3-none-manylinux_2_34_x86_64"
info = f"{package}-{version}.dist-info"
files = {
    f"{package}/__init__.py": b'"""Native walking solver runtime artifact."""\n',
    f"{package}/search.so": binary.read_bytes(),
    f"{info}/METADATA": f"Metadata-Version: 2.1\nName: tokyo-walking-native\nVersion: {version}\n".encode(),
    f"{info}/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {tag}\n".encode(),
}
record = []
for name, data in files.items():
    digest = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
    record.append(f"{name},sha256={digest},{len(data)}\n")
files[f"{info}/RECORD"] = ("".join(record) + f"{info}/RECORD,,\n").encode()
wheel = directory / f"{package}-{version}-{tag}.whl"
with ZipFile(wheel, "w") as output:
    for name, data in files.items():
        output.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
print(f"tokyo-walking-native=={version} --hash=sha256:{sha256(wheel.read_bytes()).hexdigest()}")
PY
