#!/usr/bin/env bash
set -euo pipefail
script=$1
shift
base=/srv/tokyo-compute
release=/opt/tokyo-ec2-backend/current
if [[ ! -L "$release" ]]; then
  release=$base/deploy/current
fi
if [[ -L "$release" ]]; then
  unset PYTHONPATH
  exec "$release/.venv/bin/python" -u "$release/scripts/$script" "$@"
fi
exec "$base/runtime/bin/python3.11" -u "$base/scripts/$script" "$@"
