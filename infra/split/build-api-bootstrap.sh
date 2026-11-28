#!/usr/bin/env bash
# Assemble the API-only offline runtime from the existing CPython bundle and uv lock.
set -euo pipefail
cd "$(dirname "$0")/../.."
python_archive=$(realpath "$1")
output=$(realpath -m "$2")
tmp=$(mktemp -d)
trap 'find "$tmp" -depth -delete' EXIT
mkdir -p "$tmp/scripts" "$tmp/wheels" "$tmp/deploy"
cp scripts/*.py "$tmp/scripts/"
cp infra/split/install-api-host.sh infra/split/install-static-data.py infra/split/publish_map_catalog.py \
  infra/split/publish_plateau_assets.py \
  infra/split/tokyo-regional-api.service infra/split/tokyo-frame-mirror.service \
  infra/split/tokyo-lighting-mirror.service infra/split/tokyo-lighting-mirror.timer \
  infra/split/tokyo-map-catalog-sync.service infra/split/tokyo-map-catalog-sync.timer "$tmp/"
cp infra/deploy/deploy.py infra/deploy/run-service.sh infra/deploy/install-host.sh "$tmp/deploy/"
if [[ -f infra/deploy/check-serve-data.py ]]; then
  cp infra/deploy/check-serve-data.py "$tmp/deploy/"
fi
cp "$(command -v uv)" "$tmp/uv"
zstd -dc "$python_archive" | gzip -1 > "$tmp/runtime.tar.gz"
uv export --locked --no-dev --no-emit-project --format requirements-txt --quiet |
  awk '/^[^ #]/ { copy = ($0 ~ /^(numpy|zstandard)==/) } copy { print }' > "$tmp/api.requirements"
python3 -m pip --isolated download --quiet --index-url https://pypi.org/simple \
  --require-hashes --only-binary=:all: --python-version 3.11 --implementation cp --abi cp311 \
  --platform manylinux_2_28_x86_64 --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 \
  -r "$tmp/api.requirements" -d "$tmp/wheels"
tar -C "$tmp" -czf "$output" .
