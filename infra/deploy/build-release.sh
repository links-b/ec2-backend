#!/usr/bin/env bash
set -euo pipefail
output=$(realpath -m "$1")
mkdir -p "$(dirname "$output")"
temp=$(mktemp -d)
trap 'find "$temp" -depth -delete' EXIT
mkdir "$temp/wheels"
cp -r scripts tests "$temp/"
find "$temp" -type d -name __pycache__ -prune -exec find {} -depth -delete \;
uv export --locked --no-dev --no-emit-project --no-header --format requirements-txt -o "$temp/requirements.lock" --quiet
uv export --locked --no-dev --no-emit-project --no-header --extra lighting --format requirements-txt \
  -o "$temp/requirements-lighting.lock" --quiet
python3 -m pip --isolated download --quiet --index-url https://pypi.org/simple --require-hashes --only-binary=:all: \
  --python-version 3.11 --implementation cp --abi cp311 \
  --platform manylinux_2_34_x86_64 --platform manylinux_2_28_x86_64 \
  --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 \
  -r "$temp/requirements-lighting.lock" -d "$temp/wheels"
native_walking=$(bash infra/deploy/build-walking-wheel.sh "$temp/wheels")
printf '\n%s\n' "$native_walking" >> "$temp/requirements.lock"
printf '\n%s\n' "$native_walking" >> "$temp/requirements-lighting.lock"
tar -C "$temp" -czf "$output" scripts tests requirements.lock requirements-lighting.lock wheels
