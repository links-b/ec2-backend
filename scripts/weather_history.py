"""Local time-indexed satellite observations and archived JMA wind profiles."""
from datetime import datetime, timezone
from functools import lru_cache
import json
import math
from pathlib import Path

import numpy as np

CLOUD_ARCHIVE = Path("data/noaa-himawari9/history")
WIND_ARCHIVE = Path("data/open-meteo/tokyo-history.json")
PRESSURE_LEVELS = (1000, 975, 950, 925, 900, 850, 700, 500, 400)


def archive_cloud_path(when):
    return CLOUD_ARCHIVE / f"{int(when.timestamp())}.bin"


@lru_cache(maxsize=4)
def cloud_times(version):
    return tuple(sorted(int(path.stem) for path in CLOUD_ARCHIVE.glob("*.bin") if path.stem.isdecimal()))


def cloud_archive_at(when):
    try:
        available = cloud_times(CLOUD_ARCHIVE.stat().st_mtime_ns)
    except FileNotFoundError:
        return None
    target = when.timestamp()
    observed = max((stamp for stamp in available if stamp <= target), default=None)
    return archive_cloud_path(datetime.fromtimestamp(observed, timezone.utc)) if (
        observed is not None and target - observed <= 70 * 60
    ) else None


@lru_cache(maxsize=2)
def read_wind_archive(version):
    data = json.loads(WIND_ARCHIVE.read_text())
    hourly = data["hourly"]
    times = [datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()
             for value in hourly["time"]]
    return times, hourly, data.get("elevation", 0) or 0


def hourly_interval(when):
    try:
        times, hourly, elevation = read_wind_archive(WIND_ARCHIVE.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    target = when.timestamp()
    if not times or not times[0] <= target <= times[-1]:
        return None
    right = int(np.searchsorted(times, target, side="left"))
    left = right - 1 if times[right] != target else right
    mix = (target - times[left]) / (times[right] - times[left]) if left != right else 0
    return hourly, elevation, left, right, mix


def sample(series, left, right, mix):
    a, b = series[left], series[right]
    if a is None or b is None:
        return None
    return a + (b - a) * mix


def historical_temperature(when):
    interval = hourly_interval(when)
    if interval is None:
        return None
    hourly, _, left, right, mix = interval
    return sample(hourly["temperature_2m"], left, right, mix)


def wind_vector(speed, bearing, up=0):
    angle = math.radians(bearing)
    return np.array([-speed * math.sin(angle), up, speed * math.cos(angle)])


def historical_wind(when, heights):
    interval = hourly_interval(when)
    if interval is None:
        return None
    hourly, elevation, left, right, mix = interval

    def component(suffix, index, vertical):
        speed = hourly[f"wind_speed_{suffix}"][index]
        bearing = hourly[f"wind_direction_{suffix}"][index]
        up = hourly[f"vertical_velocity_{suffix}"][index] if vertical else 0
        return wind_vector(speed, bearing, up if up is not None else 0) if (
            speed is not None and bearing is not None
        ) else None

    def at_level(suffix, vertical=False):
        a, b = component(suffix, left, vertical), component(suffix, right, vertical)
        return a + (b - a) * mix if a is not None and b is not None else None

    near_ground = at_level("10m")
    if near_ground is None:
        return None
    profile = [(0, near_ground * 0.55), (10, near_ground)]
    for pressure in PRESSURE_LEVELS:
        suffix = f"{pressure}hPa"
        altitude = sample(hourly[f"geopotential_height_{suffix}"], left, right, mix)
        wind = at_level(suffix, True)
        if wind is not None and altitude is not None and altitude - elevation > 10:
            profile.append((altitude - elevation, wind))
    profile.sort(key=lambda row: row[0])
    values = np.asarray([wind for _, wind in profile])
    levels = [height for height, _ in profile]
    return np.column_stack([np.interp(heights, levels, values[:, axis]) for axis in range(3)])
