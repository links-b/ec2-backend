"""Shared wire metadata and completed-frame catalog for the serving host and Lambda."""

import time

from ec2_format import INTERVAL, LAYERS, latest_window, name_at, oldest_slot, time_of, utc
from ec2_geo import LOCAL_CRS
from geo_origin import NORTH, WEST, WORLD

FORMAT = "tokyo-regional-1m-zstd256-v1"
KEY = "snapshots/v1/current.json"
SLOT_ROLLOVER_GRACE_S = 45


def in_rollover_grace(root, stamp, end):
    if root is None or stamp != oldest_slot(end) - INTERVAL:
        return False
    if not (root / name_at(stamp) / 'index.json').is_file():
        return False
    try:
        age = time.time() - (root / name_at(end) / 'index.json').stat().st_mtime
    except OSError:
        return False
    return 0 <= age < SLOT_ROLLOVER_GRACE_S


def completed_slots(root):
    end = latest_window(root)
    return [name_at(stamp) for stamp in range(end, oldest_slot(end) - INTERVAL, -INTERVAL)
            if (root / name_at(stamp) / "index.json").is_file()]


def listing(slots):
    return {"format": FORMAT, "cell_m": 1, "origin_m": [WEST, NORTH],
            "crs": LOCAL_CRS, "slot_interval_s": INTERVAL, "raster_shape": [WORLD, WORLD],
            "layers": LAYERS, "slots_utc": slots}


def provenance(slot, index):
    return {"slot_utc": slot, "timestamp_utc": utc(time_of(slot)).isoformat(),
            "source": index.get("source"), "satellite_cloud": index.get("satellite_cloud"),
            "wind_model": index.get("wind_model", {"method": "jma-msm-diagnostic", "height_m": 10})}
