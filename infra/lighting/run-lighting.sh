#!/usr/bin/env bash
set -euo pipefail

root=/srv/tokyo-lighting
bucket=${TOKYO_LIGHTING_BUCKET:?configure TOKYO_LIGHTING_BUCKET}
cd "$root"
deploy_root=/opt/tokyo-ec2-backend
if [[ -x "$deploy_root/current/.venv/bin/python" ]]; then
    exec 8<"$deploy_root/lock"
    flock -s 8
    release=$(readlink -f "$deploy_root/current")
    exec 7<"$release/.lease"
    flock -s 7
    flock -u 8
    exec 8<&-
    python="$release/.venv/bin/python"
    scripts="$release/scripts"
    export PYTHONPATH="$scripts:$root/atlas-site"
else
    python="$root/runtime/bin/python3.11"
    scripts=$(readlink -f "$root/scripts")
    export PYTHONPATH="$scripts:$root/atlas-site:$root/site"
fi

# A retry retains the 13:00 JST target and its original accepted weather bytes.
slot=${TOKYO_LIGHTING_TIME:-$(date -u +%F)T04:00:00+00:00}
if [[ -z "${TOKYO_LIGHTING_TIME:-}" ]]; then
    now_seconds=$(date -u +%s)
    slot_seconds=$(date -u -d "$slot" +%s)
    if ((now_seconds < slot_seconds || now_seconds > slot_seconds + 8 * 3600)); then
        exit 0
    fi
fi
slot_id=$("$python" - "$slot" <<'PY'
from datetime import datetime, timezone
import sys
when = datetime.fromisoformat(sys.argv[1])
if when.utcoffset() is None or when.microsecond or int(when.timestamp()) % 1800:
    raise SystemExit("Lighting slot must be a timezone-aware half hour")
print(when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
PY
)
state="$root/inputs/slots/$slot_id"
mkdir -p "$state"
method=${TOKYO_LIGHTING_METHOD:-prt}
[[ "$method" == prt || "$method" == path-tracing ]]
marker="$state/published-$method"
if [[ -f "$marker" || ( $method == path-tracing && -f "$state/published" ) ]]; then
    exit 0
fi

if [[ ! -s "$state/cloud.bin" && ! -s "$state/jma-msm.npz" ]]; then
    scratch=$(mktemp -d "$state/.weather.XXXXXXXX")
    trap 'rm -rf "$scratch"' EXIT
    cloud_key=${TOKYO_LIGHTING_CLOUD_KEY:-incoming/weather/cloud.bin}
    aws s3api get-object --bucket "$bucket" --key "$cloud_key" \
        --checksum-mode ENABLED "$scratch/cloud.bin" >/dev/null || :
    if [[ -s "$scratch/cloud.bin" ]] && "$python" - "$slot" "$scratch/cloud.bin" <<'PY'
from datetime import datetime
from pathlib import Path
import sys
from ec2_weather_input import read_cloud

try:
    _, observed = read_cloud(Path(sys.argv[2]))
    age = datetime.fromisoformat(sys.argv[1]).timestamp() - observed
    raise SystemExit(0 if 0 <= age <= 4200 else 1)
except (OSError, ValueError, KeyError):
    raise SystemExit(1)
PY
    then
        mv "$scratch/cloud.bin" "$state/cloud.bin"
    else
        aws s3api get-object --bucket "$bucket" --key incoming/weather/jma-msm.npz \
            --checksum-mode ENABLED "$scratch/jma-msm.npz" >/dev/null
        "$python" - "$slot" "$scratch/jma-msm.npz" <<'PY'
from datetime import datetime
from pathlib import Path
import sys
from ec2_weather_input import read_jma

when = datetime.fromisoformat(sys.argv[1]).timestamp()
read_jma(Path(sys.argv[2]), when)
PY
        mv "$scratch/jma-msm.npz" "$state/jma-msm.npz"
    fi
fi

if [[ -s "$state/cloud.bin" ]]; then
    weather=(--cloud "$state/cloud.bin")
else
    weather=(--weather "$state/jma-msm.npz")
fi
"$python" -u "$scripts/ec2_run_lightmaps.py" --time "$slot" "${weather[@]}" \
    --ktx "$root/tools/ktx" --output "$root/output" --method "$method" \
    --jobs "${TOKYO_LIGHTING_JOBS:-6}" --cpu-workers "${TOKYO_LIGHTING_CPU_WORKERS:-12}" \
    --encode-workers "${TOKYO_LIGHTING_ENCODE_WORKERS:-8}" --encode-threads 4 \
    --samples "${TOKYO_LIGHTING_SAMPLES:-16}" --bounces 20 \
    --building-resolution "${TOKYO_LIGHTING_BUILDING_RESOLUTION:-768}" \
    --ground-resolution "${TOKYO_LIGHTING_GROUND_RESOLUTION:-256}" \
    --keep-slots 2 --publish-bucket "$bucket"
touch "$marker"
find "$root/inputs/slots" -mindepth 1 -maxdepth 1 -type d -mtime +6 -exec rm -r -- {} +
