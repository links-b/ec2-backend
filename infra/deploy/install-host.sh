#!/usr/bin/env bash
set -euo pipefail
test "$(id -u)" -eq 0
bucket=$1
uv_binary=$2
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
here=$(cd "$(dirname "$0")" && pwd)
tools=/usr/local/libexec/tokyo-ec2-deploy
install -d -m 0755 "$tools" /srv/tokyo-compute/deploy
install -m 0755 "$here/deploy.py" "$here/run-service.sh" "$tools/"
install -m 0755 "$uv_binary" "$tools/uv"
"$tools/uv" --version
printf '%s\n' "$bucket" > /etc/tokyo-ec2-deploy-bucket
chmod 0644 /etc/tokyo-ec2-deploy-bucket
override() {
  local unit=$1
  shift
  local dir="/etc/systemd/system/$unit.service.d"
  install -d -m 0755 "$dir"
  printf '[Service]\nExecStart=\nExecStart=%s/run-service.sh %s\n' "$tools" "$*" > "$dir/20-release.conf"
}
override tokyo-cpu-archive ec2_cpu_archive.py --workers 128
override tokyo-s3-ingest ec2_ingest.py
override tokyo-s3-weather ec2_ingest.py --mode weather
override tokyo-regional-api ec2_region_api.py --bind 0.0.0.0 --root /srv/tokyo-compute/frames
systemctl daemon-reload
