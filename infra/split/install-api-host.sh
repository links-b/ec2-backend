#!/usr/bin/env bash
# Execute as root on the private AWS API host, from the verified bootstrap directory.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=/srv/tokyo-serve
bucket=$1
deploy_bucket=$2
static_bucket=$3
catalog_bucket=${4:-}
buckets=("$bucket" "$static_bucket")
if [[ -n "$catalog_bucket" ]]; then
  buckets+=("$catalog_bucket")
fi
for name in "${buckets[@]}"; do
  [[ "$name" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
done
install -d -m 0755 "$root" "$root/scripts"
install -d -m 0755 -o ec2-user -g ec2-user "$root/frames"
tar -xzf "$here/runtime.tar.gz" -C "$root"
ln -sfn cpython-3.11.14-linux-x86_64-gnu "$root/runtime"
install -m 0755 "$here/uv" /usr/local/bin/uv
install -m 0644 "$here"/scripts/*.py "$root/scripts/"
/usr/local/bin/uv venv --offline --python "$root/runtime/bin/python3.11" "$root/.venv"
/usr/local/bin/uv pip sync --offline --no-index --require-hashes --find-links "$here/wheels" \
  --python "$root/.venv/bin/python" "$here/api.requirements"
runuser -u ec2-user -- env PYTHONPATH="$root/scripts" "$root/.venv/bin/python" -c   'import ec2_region_api, ec2_frame_sync'
install -m 0644 "$here/tokyo-regional-api.service" /etc/systemd/system/tokyo-regional-api.service
install -m 0644 "$here/tokyo-frame-mirror.service" /etc/systemd/system/tokyo-frame-mirror.service
printf 'TOKYO_ARCHIVE_BUCKET=%s\n' "$bucket" > /etc/tokyo-frame-archive
chmod 0644 /etc/tokyo-frame-archive
bash "$here/deploy/install-host.sh" "$deploy_bucket" /usr/local/bin/uv serve
install -m 0755 "$here/install-static-data.py" "$here/publish_map_catalog.py" "$here/publish_plateau_assets.py" \
  /usr/local/libexec/tokyo-ec2-deploy/
if [[ -n "$catalog_bucket" ]]; then
  printf '%s\n' "$catalog_bucket" > /etc/.tokyo-map-catalog-bucket.next
  chmod 0644 /etc/.tokyo-map-catalog-bucket.next
  mv -T /etc/.tokyo-map-catalog-bucket.next /etc/tokyo-map-catalog-bucket
fi
install -m 0644 "$here/tokyo-lighting-mirror.service" "$here/tokyo-lighting-mirror.timer" /etc/systemd/system/
install -m 0644 "$here/tokyo-map-catalog-sync.service" "$here/tokyo-map-catalog-sync.timer" /etc/systemd/system/
printf 'TOKYO_STATIC_INGEST_BUCKET=%s\n' "$static_bucket" > /etc/tokyo-static-ingest
chmod 0644 /etc/tokyo-static-ingest
systemctl daemon-reload
systemctl enable --now tokyo-regional-api.service tokyo-frame-mirror.service tokyo-lighting-mirror.timer \
  tokyo-map-catalog-sync.timer
curl --fail --silent --retry 4 --retry-connrefused http://127.0.0.1:8765/health
