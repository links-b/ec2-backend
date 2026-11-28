"""Compact cloud column thickness estimates for the satellite renderer."""
import json
import struct

import numpy as np

MAX_DEPTH_M = 3200


def encode_thickness(coverage, infrared, brightness=None):
    coverage = np.clip(np.nan_to_num(coverage), 0.0, 1.0)
    cold_signal = np.clip(np.nan_to_num(infrared), 0.0, 1.0)
    if brightness is None:
        reflectance_signal = coverage
    else:
        reflectance_signal = np.clip((np.nan_to_num(brightness) - 0.22) / 0.55, 0.0, 1.0)
    depth_m = (180.0 + 1800.0 * reflectance_signal + 950.0 * cold_signal) * np.sqrt(coverage)
    return np.rint(np.clip(depth_m / MAX_DEPTH_M, 0.0, 1.0) * 255.0).astype("u1")


def decode_clouds(data):
    header_size, = struct.unpack_from("<I", data)
    offset = 4 + header_size
    header = json.loads(data[4:offset])
    size = header["size"]
    pixels = np.frombuffer(data, "u1", offset=offset).reshape(size, size, 4)
    if "cloud_depth_max_m" not in header:
        # Earlier recordings carry cloud signal but no stored thickness channel.
        pixels = pixels.copy()
        coverage = pixels[:, :, :3].sum(axis=-1) / 255.0
        coverage *= pixels[:, :, 3] / 255.0
        pixels[:, :, 3] = encode_thickness(coverage, coverage)
        header["cloud_depth_max_m"] = MAX_DEPTH_M
        header["cloud_depth_source"] = "cloud-signal"
    return pixels, header


def has_cloud_depth(path):
    try:
        with path.open("rb") as file:
            size, = struct.unpack("<I", file.read(4))
            return bool(json.loads(file.read(size)).get("cloud_depth_max_m"))
    except (OSError, ValueError, struct.error):
        return False
