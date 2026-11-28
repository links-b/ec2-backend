#!/usr/bin/env bash
set -euo pipefail

bucket=${1:?ingest bucket}
root=/srv/tokyo-lighting
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

fetch() {
    aws s3api get-object --bucket "$bucket" --key "$1" --checksum-mode ENABLED "$2" >/dev/null
}
install -d -m 0755 "$root"
exec 9>"$root/.bootstrap.lock"
flock -x 9
for file in geometry.tar runtime.tar.zst site.tar.zst codecs.tar.zst; do
    fetch "incoming/bootstrap/$file" "$stage/$file"
done
wheel=xatlas-0.0.11-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl
fetch "incoming/lighting-inputs/tools/$wheel" "$stage/$wheel"
fetch incoming/lighting-inputs/tools/ktx-4.4.2.tar.bz2 "$stage/ktx.tar.bz2"
printf '%s  %s\n' \
    6cdabbf91ee79160cf497146de329c8b0ce9eff8d5e3a2dcccfeb6efa6f0b063 "$stage/geometry.tar" \
    162798f7b62eee58ce0eae5edd2cacd60fb68593c00a4cab462252378110c238 "$stage/runtime.tar.zst" \
    60e630c596272153dcd7a7c7e538894e9e731c42445435ce11ffe413ec5b6c5d "$stage/site.tar.zst" \
    ed2e25c9237bda6e68daba52ac3bcc4fa780dc7caa83e212812bd7ecc3880045 "$stage/codecs.tar.zst" \
    c044ee009a427898b26c0929646bfb0e0356f6762be40a140f4af41a33026208 "$stage/$wheel" \
    a8781bad05f9624edbf910b7f258cd0a4ba7d3e63b49ecc0a0ab440bf6a0a245 "$stage/ktx.tar.bz2" | sha256sum -c

for kind in geometry runtime site codecs ktx atlas-site; do
    mkdir "$stage/$kind"
done
tar -xf "$stage/geometry.tar" -C "$stage/geometry" --no-same-owner --no-same-permissions
tar --zstd -xf "$stage/runtime.tar.zst" -C "$stage/runtime" --no-same-owner --no-same-permissions
tar --zstd -xf "$stage/site.tar.zst" -C "$stage/site" --no-same-owner --no-same-permissions
tar --zstd -xf "$stage/codecs.tar.zst" -C "$stage/codecs" --no-same-owner --no-same-permissions
tar -jxf "$stage/ktx.tar.bz2" -C "$stage/ktx" --no-same-owner --no-same-permissions

python=$(find "$stage/runtime" -type f -path '*/bin/python3.11' -print -quit)
[ -n "$python" ]
runtime=${python%/bin/python3.11}
site=$(find "$stage/site" -type d -name warp -print -quit)
[ -n "$site" ]
site=${site%/warp}
codecs=$(find "$stage/codecs" -type d -name zstandard -print -quit)
[ -n "$codecs" ]
cp -a "${codecs%/zstandard}/." "$site/"
manifest=$(find "$stage/geometry" -name manifest.json -print -quit)
[ -n "$manifest" ]
geometry=${manifest%/manifest.json}
ktx=$(find "$stage/ktx" -type f -path '*/bin/ktx' -print -quit)
[ -n "$ktx" ]
ktx_root=${ktx%/bin/ktx}

/usr/bin/python3 -m zipfile -e "$stage/$wheel" "$stage/atlas-site"
/usr/bin/python3 - "$manifest" <<'PY'
import json
from pathlib import Path
import sys
path = Path(sys.argv[1])
tiles = json.loads(path.read_text())["tiles"]
if len(tiles) != 672 or any(not (path.parent / f"{tile['id']}.{suffix}").is_file()
                            for tile in tiles for suffix in ("bin.gz", "mat.gz")):
    raise SystemExit("Incomplete PLATEAU geometry archive")
print(f"PLATEAU source contains {len(tiles)} complete tiles")
PY

install -d -m 0755 "$root/public" "$root/tools" "$root/scripts"
install -d -o ec2-user -g ec2-user -m 0750 "$root/inputs" "$root/output"
install -d -o ec2-user -g ec2-user -m 0750 "$root/cache"
for path in runtime site atlas-site public/plateau tools/ktx-4.4.2; do
    if [[ -e "$root/$path" ]]; then
        echo "Bootstrap path already exists: $path" >&2
        exit 1
    fi
done
mv "$runtime" "$root/runtime"
mv "$site" "$root/site"
mv "$stage/atlas-site" "$root/atlas-site"
mv "$geometry" "$root/public/plateau"
mv "$ktx_root" "$root/tools/ktx-4.4.2"
ln -s ktx-4.4.2/bin/ktx "$root/tools/ktx"
chown -R root:root "$root/runtime" "$root/site" "$root/atlas-site" "$root/public" "$root/tools"
chmod -R go-w "$root/runtime" "$root/site" "$root/atlas-site" "$root/public" "$root/tools"
runuser -u ec2-user -- env PYTHONPATH="$root/atlas-site:$root/site" \
    "$root/runtime/bin/python3.11" -c 'import numpy, warp, xatlas, zstandard'
runuser -u ec2-user -- "$root/tools/ktx" --version
