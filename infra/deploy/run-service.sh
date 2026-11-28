#!/usr/bin/env bash
set -euo pipefail
script=$1
shift
role=combined
if [[ -f /etc/tokyo-ec2-deploy-role ]]; then
  read -r role < /etc/tokyo-ec2-deploy-role
fi
base=/srv/tokyo-compute
if [[ "$role" == serve ]]; then
  base=/srv/tokyo-serve
fi
release=/opt/tokyo-ec2-backend/current
if [[ ! -L "$release" ]]; then
  release=$base/deploy/current
fi
if [[ -L "$release" ]]; then
  unset PYTHONPATH
  exec "$release/.venv/bin/python" -u "$release/scripts/$script" "$@"
fi
if [[ "$role" == serve ]]; then
  exec "$base/.venv/bin/python" -u "$base/scripts/$script" "$@"
fi
exec "$base/runtime/bin/python3.11" -u "$base/scripts/$script" "$@"
