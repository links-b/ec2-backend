#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
python3 - "$1" <<'PY'
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

modules = ("ec2_catalog_lambda", "ec2_grid", "ec2_geo", "geo_origin", "ec2_map_data", "ec2_request_identity",
           "ec2_format", "ec2_snapshot_catalog", "ec2_catalog_assets", "ec2_location_search")
with ZipFile(sys.argv[1], "w", ZIP_DEFLATED, compresslevel=9) as destination:
    for name in modules:
        source = Path("scripts", name + ".py")
        compile(source.read_bytes(), str(source), "exec")
        entry = ZipInfo(source.name)
        entry.external_attr = 0o644 << 16
        destination.writestr(entry, source.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=9)
PY
