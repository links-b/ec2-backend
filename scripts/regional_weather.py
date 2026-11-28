"""Sample hourly JMA MSM on a regional lattice for the five-minute map model."""
from datetime import datetime, timedelta, timezone
import json
import math
import time
from urllib.parse import urlencode
from urllib.request import urlopen

import numpy as np

from geo_origin import LAT, LON, RADIUS
from regional_store import DIRECTORY, FORCING_SIZE as SITES, FORCING_STEP as SPACING, NORTH, WEST
from solar import solar_position

WEATHER = DIRECTORY / "jma-msm.npz"
REFRESH_SECONDS = 3 * 3600
API = "https://historical-forecast-api.open-meteo.com/v1/forecast"
PRESSURES = (1000, 975, 950, 925, 900, 850, 700)
VARIABLES = ["cloud_cover", "wind_speed_10m", "wind_direction_10m"]
for pressure in PRESSURES:
    VARIABLES.extend((f"vertical_velocity_{pressure}hPa", f"geopotential_height_{pressure}hPa"))


def coordinates():
    for row in range(SITES):
        z = NORTH + row * SPACING
        lat = math.degrees(math.atan(math.sinh(math.asinh(math.tan(math.radians(LAT))) - z / RADIUS)))
        for col in range(SITES):
            lon = LON + math.degrees((WEST + col * SPACING) / RADIUS)
            yield lat, lon


def fetch(now):
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    locations = list(coordinates())
    frames, stamps = [], None
    for start in range(0, len(locations), 32):
        latitudes, longitudes = zip(*locations[start:start + 32])
        query = urlencode({
            "latitude": ",".join(f"{value:.5f}" for value in latitudes),
            "longitude": ",".join(f"{value:.5f}" for value in longitudes),
            "models": "jma_msm", "cell_selection": "nearest", "timezone": "UTC",
            "wind_speed_unit": "ms", "hourly": ",".join(VARIABLES),
            "start_date": (now - timedelta(days=1)).date().isoformat(),
            "end_date": (now + timedelta(hours=3)).date().isoformat(),
        })
        with urlopen(API + "?" + query, timeout=35) as response:
            records = json.load(response)
        if not isinstance(records, list) or len(records) != len(latitudes):
            raise ValueError("Unexpected JMA MSM grid response")
        for record in records:
            hourly = record["hourly"]
            times = np.array([int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())
                              for value in hourly["time"]])
            if stamps is None:
                stamps = times
            elif not np.array_equal(stamps, times):
                raise ValueError("JMA MSM times are misaligned")
            cloud, speed, bearing = (np.asarray(hourly[name], dtype=float) for name in VARIABLES[:3])
            if not (np.isfinite(cloud) & np.isfinite(speed) & np.isfinite(bearing)).all():
                raise ValueError("JMA MSM surface grid has missing samples")
            if (record["hourly_units"]["wind_speed_10m"] != "m/s" or
                    record["hourly_units"]["vertical_velocity_950hPa"] != "m/s"):
                raise ValueError("Unexpected JMA MSM wind units")
            bearing = np.deg2rad(bearing)
            elevation = float(record["elevation"])
            # Use the lowest pressure level at least 50 m above the model surface.
            vertical = np.zeros(len(stamps))
            for pressure in reversed(PRESSURES):
                here = np.asarray(hourly[f"vertical_velocity_{pressure}hPa"], dtype=float)
                agl = np.asarray(hourly[f"geopotential_height_{pressure}hPa"], dtype=float) - elevation
                vertical = np.where((agl >= 50) & np.isfinite(here), here * 10.0 / np.maximum(agl, 50), vertical)
            frames.append(np.stack((cloud / 100.0, -speed * np.sin(bearing), speed * np.cos(bearing),
                                    vertical, np.full(len(stamps), elevation)), axis=-1))
    data = np.asarray(frames, dtype="f4").reshape(SITES, SITES, -1, 5).transpose(2, 0, 1, 3)
    temporary = WEATHER.with_suffix(".tmp")
    with temporary.open("wb") as output:
        np.savez_compressed(output, stamps=stamps, data=data)
    temporary.replace(WEATHER)
    return stamps, data


def load(now, refresh=False):
    try:
        with np.load(WEATHER) as stored:
            cached = stored["stamps"], stored["data"]
        if cached[0][0] <= (now - timedelta(hours=24)).timestamp() <= now.timestamp() <= cached[0][-1]:
            if not refresh or time.time() - WEATHER.stat().st_mtime < REFRESH_SECONDS:
                return cached
        else:
            cached = None
    except (OSError, ValueError, KeyError):
        cached = None
    try:
        return fetch(now)
    except (OSError, ValueError, KeyError):
        if cached is None:
            raise
        return cached


def interpolate_jma(archive, stamp):
    stamps, data = archive
    if not stamps[0] <= stamp <= stamps[-1]:
        raise ValueError("Regional wind is outside the weather archive")
    right = min(int(np.searchsorted(stamps, stamp, side="right")), len(stamps) - 1)
    left = right - 1
    mix = (stamp - stamps[left]) / (stamps[right] - stamps[left])
    return data[left] + mix * (data[right] - data[left])


def forcing(archive, stamp):
    cloud, east, south, vertical, terrain = np.moveaxis(interpolate_jma(archive, stamp), -1, 0)
    dz, dx = np.gradient(terrain, SPACING)
    convergence = np.gradient(east, SPACING, axis=1) + np.gradient(south, SPACING, axis=0)
    # Low-level vertical-motion diagnostic: background, terrain-following flow and mass convergence.
    w = vertical + east * dx + south * dz - 10.0 * convergence
    when = datetime.fromtimestamp(stamp, timezone.utc)
    sun = np.asarray([solar_position(when, lat, lon) for lat, lon in coordinates()], dtype="f4")
    return np.concatenate((sun.reshape(SITES, SITES, 3), cloud[..., None], w[..., None]), axis=-1)


if __name__ == "__main__":
    times, grid = load(datetime.now(timezone.utc), refresh=True)
    print(f"JMA MSM: {len(times)} hourly values × {grid.shape[1] * grid.shape[2]} locations", flush=True)
