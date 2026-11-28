#!/usr/bin/env bash
# Run through SSM, with integrity pins supplied by the deployment operator.
set -euo pipefail

bucket=${1:?ingest bucket}
revision=${2:?source manifest SHA-256}
bootstrap_sha=${3:?bootstrap SHA-256}
installer_sha=${4:?installer SHA-256}
for digest in "$revision" "$bootstrap_sha" "$installer_sha"; do
    [[ "$digest" =~ ^[0-9a-f]{64}$ ]]
done
root=/srv/tokyo-lighting
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
fetch() {
    aws s3api get-object --bucket "$bucket" --key "incoming/lighting-inputs/$1" --checksum-mode ENABLED "$2" >/dev/null
}
if [[ ! -x "$root/runtime/bin/python3.11" || ! -x "$root/tools/ktx" ]]; then
    fetch bootstrap-worker.sh "$stage/bootstrap-worker.sh"
    printf '%s  %s\n' "$bootstrap_sha" "$stage/bootstrap-worker.sh" | sha256sum -c
    bash "$stage/bootstrap-worker.sh" "$bucket"
fi
fetch install-code.sh "$stage/install-code.sh"
printf '%s  %s\n' "$installer_sha" "$stage/install-code.sh" | sha256sum -c
bash "$stage/install-code.sh" "$bucket" "$revision"

nproc
ls -ld "$root"/{runtime,site,tools,public/plateau,scripts,inputs,output}
