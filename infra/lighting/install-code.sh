#!/usr/bin/env bash
# Activate a documented content-addressed source bundle on the private worker.
set -euo pipefail

bucket=${1:?ingest bucket}
digest=${2:?source manifest SHA-256}
[[ "$digest" =~ ^[0-9a-f]{64}$ ]]
root=/srv/tokyo-lighting
stage=$(mktemp -d "$root/.code.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
exec 9>"$root/.code.lock"
flock -x 9
prefix="incoming/lighting-inputs/code/$digest"
fetch() {
    aws s3api get-object --bucket "$bucket" --key "$prefix/$1" --checksum-mode ENABLED "$stage/$1" >/dev/null
}
fetch manifest.sha256
printf '%s  %s\n' "$digest" "$stage/manifest.sha256" | sha256sum -c
while read -r hash file; do
    [[ "$hash" =~ ^[0-9a-f]{64}$ && "$file" =~ ^[a-z0-9_]+[.]py$ ]]
    fetch "$file"
done < "$stage/manifest.sha256"
(
    cd "$stage"
    sha256sum -c manifest.sha256
)
install -d -m 0755 "$root/code"
if [[ ! -d "$root/code/$digest" ]]; then
    chmod 0755 "$stage"
    chmod 0644 "$stage/"*
    mv "$stage" "$root/code/$digest"
fi
if [[ -d "$root/scripts" && ! -L "$root/scripts" ]]; then
    rmdir "$root/scripts"
fi
rm -f "$root/.scripts-next"
ln -s "code/$digest" "$root/.scripts-next"
mv -Tf "$root/.scripts-next" "$root/scripts"
