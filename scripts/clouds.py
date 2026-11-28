#!/usr/bin/env python3
"""Prepare a Tokyo-area cloud texture from NOAA Himawari-9 AHI observations."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import shutil
import struct
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
from urllib.parse import urlencode
from urllib.request import urlopen
from xml.etree import ElementTree

import numpy as np
from pyresample.geometry import AreaDefinition
from satpy import Scene

from solar import solar_position
from cloud_model import MAX_DEPTH_M, encode_thickness, has_cloud_depth
from weather_history import archive_cloud_path, historical_temperature, historical_wind

BUCKET = "https://noaa-himawari9.s3.amazonaws.com/"
PRODUCT = "AHI-L1b-Japan"
ROOT = Path("data/noaa-himawari9")
OUTPUT = ROOT / "tokyo-clouds.bin"
ORIGIN = (35.68124, 139.76713)
RADIUS = 6378137
SPAN = 440_000
SIZE = 440
LEVELS = [1100, 3300, 7200]
BANDS = ("B03", "B13")
FILE = re.compile(r"HS_H09_(\d{8}_\d{4})_(B03|B13)_(JP0[1-4])_R(?:05|20)_S0101\.DAT\.bz2$")


def parse_scan(path):
    match = FILE.fullmatch(Path(path).name)
    if not match:
        return None
    stamp, band, scan = match.groups()
    start = datetime.strptime(stamp, "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
    return start + timedelta(seconds=(int(scan[-1]) - 1) * 150), band


def pairs(paths):
    grouped = {}
    for path in paths:
        parsed = parse_scan(path)
        if parsed:
            when, band = parsed
            grouped.setdefault(when, {})[band] = path
    return {when: [band_map[band] for band in BANDS]
            for when, band_map in grouped.items() if len(band_map) == 2}


def available_scans(now):
    slot = now.replace(minute=now.minute // 10 * 10, second=0, microsecond=0)
    for offset in range(0, 40, 10):
        date = slot - timedelta(minutes=offset)
        prefix = date.strftime(f"{PRODUCT}/%Y/%m/%d/%H%M/")
        url = BUCKET + "?" + urlencode({"list-type": 2, "prefix": prefix})
        with urlopen(url, timeout=20) as response:
            keys = [node.text for node in ElementTree.parse(response).findall(".//{*}Key")]
        yield from sorted(pairs(keys).items(), reverse=True)


def download(key, scratch):
    local = ROOT / key
    if local.is_file():
        return local
    path = scratch / Path(key).name
    with urlopen(BUCKET + key, timeout=30) as response, path.open("wb") as file:
        shutil.copyfileobj(response, file)
        if response.length not in (0, None):
            raise OSError(f"Incomplete transfer: {key}")
    return path


def wind_at_levels(when):
    forecasts = []
    for path in Path("data/wind").glob("*.bin"):
        try:
            with path.open("rb") as file:
                size, = struct.unpack("<I", file.read(4))
                header = json.loads(file.read(size))
            for index, value in enumerate(header["valid_time"]):
                valid = datetime.fromisoformat(value)
                forecasts.append((abs((valid - when).total_seconds()), -header["shape"][3],
                                  path, index, valid, header, size))
        except (OSError, ValueError, KeyError, struct.error):
            continue

    for age, _, path, index, valid, header, size in sorted(forecasts):
        if age > 18 * 3600:
            break
        data = np.memmap(path, dtype="<f4", offset=4 + size, shape=tuple(header["shape"]), mode="r")
        y = int(np.argmin(np.abs(np.array(header["latitude_deg"]) - ORIGIN[0])))
        x = int(np.argmin(np.abs(np.array(header["longitude_deg"]) - ORIGIN[1])))
        profile = data[index, :, y, x]
        valid_levels = profile[:, 3] > 0
        if not valid_levels.any():
            continue
        heights = np.asarray(header["altitude_m"])[valid_levels]
        # Use the highest valid wind for clouds above the forecast grid.
        winds = np.column_stack([np.interp(LEVELS, heights, profile[valid_levels, axis])
                                 for axis in (0, 1)])
        winds[:, 1] *= -1  # +z is south in the map.
        return winds.round(2).tolist(), {"file": path.name, "valid": valid.isoformat()}
    return [[0, 0] for _ in LEVELS], None


def reference_temperature(when, thermal, archived):
    if archived:
        sampled = historical_temperature(when)
        return (sampled + 273.15, True) if sampled is not None else (float(np.nanpercentile(thermal, 90)) + 3, False)
    path = Path("data/open-meteo/current_best_match_35.68_139.76.json")
    try:
        snapshot = json.loads(path.read_text())
        current = snapshot["current"]
        sampled = datetime.fromisoformat(current["time"]) - timedelta(seconds=snapshot["utc_offset_seconds"])
        if abs((sampled.replace(tzinfo=timezone.utc) - when).total_seconds()) < 4 * 3600:
            return float(current["temperature_2m"]) + 273.15, True
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return float(np.nanpercentile(thermal, 90)) + 3, False


def smoothstep(lo, hi, value):
    x = np.clip((value - lo) / (hi - lo), 0, 1)
    return x * x * (3 - 2 * x)


def write_cloud(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=path.stem, suffix=".tmp", delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(payload)
            temp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def make_cloud_texture(when, paths, output=OUTPUT):
    sat = Scene(reader="ahi_hsd", filenames=[str(path) for path in paths],
                reader_kwargs={"mask_space": False})
    bands = [parse_scan(path)[1] for path in paths]
    sat.load(bands)
    lat, lon = ORIGIN
    latitude = math.radians(lat)
    y0 = RADIUS * math.cos(latitude) * math.asinh(math.tan(latitude))
    bounds = (-SPAN / 2, -SPAN / 2, SPAN / 2, SPAN / 2)
    projection = f"+proj=merc +lon_0={lon} +lat_ts={lat} +R={RADIUS} +y_0={-y0} +units=m"
    grid = AreaDefinition("tokyo", "Tokyo", "tokyo_mercator", projection, SIZE, SIZE, bounds)
    cropped = sat.resample(grid, radius_of_influence=4500)
    thermal = cropped["B13"].values
    archived = output != OUTPUT
    temperature, open_meteo = reference_temperature(when, thermal, archived)
    cold = temperature - thermal
    sun_up = solar_position(when, *ORIGIN)[1]
    infrared = smoothstep(9, 36, cold)
    brightness = None
    if sun_up > 0.12 and "B03" in bands:
        reflectance = cropped["B03"].values / 100
        brightness = reflectance / max(sun_up, 0.20)
        visible = smoothstep(0.32, 0.65, brightness)
        cold_cloud = infrared * smoothstep(0.18, 0.43, brightness)
        cloud = np.maximum(cold_cloud, visible * smoothstep(1, 9, cold))
    else:
        cloud = infrared
    altitude = np.clip(cold * (1000 / 6.5), LEVELS[0], LEVELS[-1])
    alpha = np.nan_to_num(cloud, nan=0.0)
    channels = []
    for index, level in enumerate(LEVELS):
        lower = LEVELS[max(0, index - 1)]
        upper = LEVELS[min(len(LEVELS) - 1, index + 1)]
        weight = np.where(altitude < level,
                          (altitude - lower) / max(1, level - lower),
                          (upper - altitude) / max(1, upper - level))
        weight = np.where(altitude == level, 1, weight)
        channels.append((np.nan_to_num(np.clip(weight, 0, 1)) * alpha * 255).round().astype("u1"))
    channels.append(encode_thickness(alpha, infrared, brightness))
    pixels = np.stack(channels, axis=-1)

    if archived:
        profile = historical_wind(when, LEVELS)
        winds = profile[:, [0, 2]].round(2).tolist() if profile is not None else [[0, 0] for _ in LEVELS]
        wind_source = {"model": "Open-Meteo JMA MSM"} if profile is not None else None
    else:
        winds, wind_source = wind_at_levels(when)
    metadata = {"observed": when.isoformat(), "size": SIZE, "span": SPAN, "levels": LEVELS,
                "wind": winds, "wind_source": wind_source, "open_meteo_temperature": open_meteo,
                "cloud_depth_max_m": MAX_DEPTH_M, "cloud_depth_source": "visible-infrared" if brightness is not None else "infrared",
                "files": [path.name for path in paths]}
    header = json.dumps(metadata, separators=(",", ":")).encode()
    payload = struct.pack("<I", len(header)) + header + pixels.tobytes()
    write_cloud(output, payload)
    if not archived:
        write_cloud(archive_cloud_path(when), payload)
    coverage = np.count_nonzero(alpha > 0.15) / alpha.size
    print(f"{when.isoformat()} · {SIZE}×{SIZE} · cloud signal >0.15: {coverage:.1%}", flush=True)


def last_output():
    try:
        with OUTPUT.open("rb") as file:
            size, = struct.unpack("<I", file.read(4))
            return datetime.fromisoformat(json.loads(file.read(size))["observed"])
    except (OSError, ValueError, KeyError, struct.error):
        return datetime.min.replace(tzinfo=timezone.utc)


def local_scans():
    return pairs((ROOT / PRODUCT).rglob("*.DAT.bz2"))


def refresh():
    previous = last_output()
    depth_ready = has_cloud_depth(OUTPUT)
    for when, keys in available_scans(datetime.now(timezone.utc)):
        if when < previous or (when == previous and depth_ready):
            return
        with TemporaryDirectory(prefix="tokyo-ahi-") as directory:
            with ThreadPoolExecutor(max_workers=2) as pool:
                paths = list(pool.map(lambda key: download(key, Path(directory)), keys))
            make_cloud_texture(when, paths)
        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="Check NOAA S3 every two minutes")
    args = parser.parse_args()
    local = local_scans()
    if local:
        when = max(local)
        if when > last_output():
            make_cloud_texture(when, local[when])
    elif not args.watch:
        parser.error("No complete local B03/B13 observation was found")
    if args.watch:
        observed = last_output()
        if OUTPUT.is_file() and not archive_cloud_path(observed).is_file():
            write_cloud(archive_cloud_path(observed), OUTPUT.read_bytes())
        while True:
            try:
                refresh()
            except Exception as error:
                print(f"Cloud update failed: {error}", flush=True)
            time.sleep(120)


if __name__ == "__main__":
    main()
