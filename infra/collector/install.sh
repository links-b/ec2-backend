#!/usr/bin/env bash
set -euo pipefail
source_tree=$1
ingest_bucket=$2
deploy_bucket=$3
root=/opt/tokyo-collector
for bucket in "$ingest_bucket" "$deploy_bucket"; do
  [[ $bucket =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
done
dnf install -y python3.11 python3.11-pip
install -d -m 0755 "$root" /usr/local/libexec
python3.11 -m venv "$root/bootstrap"
"$root/bootstrap/bin/pip" --disable-pip-version-check install --only-binary=:all: 'uv==0.13.7'
id -u tokyo-collector >/dev/null 2>&1 || useradd --system --no-create-home --shell /sbin/nologin tokyo-collector
printf 'TOKYO_INGEST_BUCKET=%s\nAWS_DEFAULT_REGION=%s\n' "$ingest_bucket" "${AWS_DEFAULT_REGION:-ap-northeast-1}"   > /etc/tokyo-collector.env
chmod 0644 /etc/tokyo-collector.env
printf '%s\n' "$deploy_bucket" > /etc/tokyo-collector-deploy-bucket
chmod 0644 /etc/tokyo-collector-deploy-bucket
install -m 0755 "$source_tree/infra/collector/deploy.py" /usr/local/libexec/tokyo-collector-deploy
artifact=$(mktemp)
trap 'unlink "$artifact"' EXIT
tar -czf "$artifact" -C "$source_tree" --exclude=__pycache__ scripts pyproject.toml uv.lock .python-version
digest=$(sha256sum "$artifact" | cut -d' ' -f1)
if [[ ! -L "$root/current" ]]; then
  /usr/bin/python3.11 /usr/local/libexec/tokyo-collector-deploy bootstrap "$digest" "$artifact"
fi
install -m 0644 "$source_tree/infra/collector/tokyo-source-collector@.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable tokyo-source-collector@weather
systemctl restart tokyo-source-collector@weather
