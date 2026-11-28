#!/usr/bin/env bash
set -euo pipefail

base=$(dirname "$(realpath "$0")")
bucket=${1:?existing ingest bucket}
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
install -d -m 0755 /usr/local/libexec/tokyo-lighting
install -m 0755 "$base/run-lighting.sh" /usr/local/libexec/tokyo-lighting/run-lighting.sh
for unit in tokyo-lighting-{bake.service,bake.timer,runtime.service,poweroff.service}; do
    install -m 0644 "$base/$unit" "/etc/systemd/system/$unit"
done
install -d -m 0750 /etc/tokyo-lighting
if [[ ! -f /etc/tokyo-lighting/worker.conf ]]; then
    umask 027
    printf 'TOKYO_LIGHTING_BUCKET=%s\n' "$bucket" >/etc/tokyo-lighting/worker.conf
fi
systemctl daemon-reload
