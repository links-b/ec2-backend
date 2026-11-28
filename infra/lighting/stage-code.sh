#!/usr/bin/env bash
# Stage source only. All geometry, lighting, and codec work runs on EC2.
set -euo pipefail

source_dir=${1:?backend scripts directory}
bucket=${2:?ingest bucket}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
(
    cd "$source_dir"
    LC_ALL=C sha256sum -- *.py > "$work/manifest.sha256"
)
read -r digest _ < <(sha256sum -- "$work/manifest.sha256")
prefix="s3://$bucket/incoming/lighting-inputs/code/$digest"
while read -r hash file; do
    [[ "$hash" =~ ^[0-9a-f]{64}$ && "$file" =~ ^[a-z0-9_]+[.]py$ ]]
    aws s3 cp "$source_dir/$file" "$prefix/$file" --only-show-errors --checksum-algorithm SHA256
done < "$work/manifest.sha256"
aws s3 cp "$work/manifest.sha256" "$prefix/manifest.sha256" --only-show-errors --checksum-algorithm SHA256
printf '%s\n' "$digest"
