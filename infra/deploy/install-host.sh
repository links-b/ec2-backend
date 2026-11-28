#!/usr/bin/env bash
set -euo pipefail
test "$(id -u)" -eq 0
bucket=$1
uv_binary=$2
role=${3:-combined}
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
[[ "$role" == combined || "$role" == compute || "$role" == serve || "$role" == lighting ]]
here=$(cd "$(dirname "$0")" && pwd)
tools=/usr/local/libexec/tokyo-ec2-deploy
install -d -m 0755 "$tools" /opt/tokyo-ec2-backend
install -m 0755 "$here/deploy.py" "$here/run-service.sh" "$tools/"
if [[ "$role" == lighting ]]; then
  install -m 0755 "$here/apply-bake-current.py" "$tools/"
elif [[ "$role" == serve ]]; then
  install -m 0755 "$here/check-serve-data.py" "$tools/"
fi
install -m 0755 "$uv_binary" "$tools/uv"
"$tools/uv" --version
printf '%s\n' "$bucket" > /etc/tokyo-ec2-deploy-bucket
chmod 0644 /etc/tokyo-ec2-deploy-bucket
printf '%s\n' "$role" > /etc/tokyo-ec2-deploy-role
chmod 0644 /etc/tokyo-ec2-deploy-role
override() {
  local unit=$1
  shift
  local dir="/etc/systemd/system/$unit.service.d"
  install -d -m 0755 "$dir"
  printf '[Service]\nExecStart=\nExecStart=%s/run-service.sh %s\n' "$tools" "$*" > "$dir/20-release.conf"
}
if [[ "$role" == serve ]]; then
  override tokyo-frame-mirror ec2_frame_sync.py mirror
  override tokyo-regional-api ec2_region_api.py --bind 0.0.0.0 --root /srv/tokyo-serve/frames --workers 4
elif [[ "$role" != lighting ]]; then
  override tokyo-cpu-archive ec2_cpu_archive.py --workers 128
  override tokyo-s3-ingest ec2_ingest.py
  override tokyo-s3-weather ec2_ingest.py --mode weather
  if [[ "$role" == combined ]]; then
    override tokyo-regional-api ec2_region_api.py --bind 0.0.0.0 --root /srv/tokyo-compute/frames
  fi
fi
if [[ "$role" == compute ]]; then
  install -m 0644 "$here/tokyo-compute-deploy.service" "$here/tokyo-compute-deploy.timer" /etc/systemd/system/
fi
systemctl daemon-reload
if [[ "$role" == compute ]]; then
  systemctl enable --now tokyo-compute-deploy.timer
fi
