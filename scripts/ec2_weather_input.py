"""Validate immutable weather inputs at the production ingestion boundary."""
from datetime import datetime
from math import prod
import struct
from zipfile import BadZipFile, ZipFile

import numpy as np

from cloud_model import decode_clouds
from regional_store import FORCING_SIZE


MAX_JMA_BYTES = 8 * 1024**2
MAX_CLOUD_BYTES = 68 * 1024**2


def validate_jma_member(archive, member):
    with archive.open(member) as stream:
        version = np.lib.format.read_magic(stream)
        if version not in ((1, 0), (2, 0)):
            raise ValueError("Unsupported JMA array header")
        parse = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
        shape, _, dtype = parse(stream)
        if not shape or not 2 <= shape[0] <= 192:
            raise ValueError("Unexpected JMA array length")
        if member.filename == "stamps.npy":
            valid = len(shape) == 1 and np.issubdtype(dtype, np.signedinteger)
        else:
            valid = shape[1:] == (FORCING_SIZE, FORCING_SIZE, 5) and np.issubdtype(dtype, np.floating)
        if not valid or stream.tell() + prod(shape) * dtype.itemsize != member.file_size:
            raise ValueError("Invalid JMA array dimensions")


def read_jma(path, stamp=None):
    try:
        if not 0 < path.stat().st_size <= MAX_JMA_BYTES:
            raise ValueError("JMA archive exceeds size limit")
        with ZipFile(path) as archive:
            members = archive.infolist()
            if (len(members) != 2 or {member.filename for member in members} != {"stamps.npy", "data.npy"}
                    or sum(member.file_size for member in members) > MAX_JMA_BYTES):
                raise ValueError("Unexpected JMA archive members")
            for member in members:
                validate_jma_member(archive, member)
        with np.load(path, allow_pickle=False) as archive:
            stamps, values = archive["stamps"], archive["data"]
    except (BadZipFile, KeyError, EOFError) as error:
        raise ValueError("Invalid JMA archive") from error
    if (stamps.ndim != 1 or not 2 <= stamps.size <= 192 or not np.issubdtype(stamps.dtype, np.signedinteger)
            or np.any(stamps[1:] <= stamps[:-1]) or values.shape != (stamps.size, FORCING_SIZE, FORCING_SIZE, 5)
            or not np.issubdtype(values.dtype, np.floating) or not np.isfinite(values).all()):
        raise ValueError("Invalid JMA timestamps or forecast grid")
    if stamp is not None and not int(stamps[0]) <= stamp <= int(stamps[-1]):
        raise ValueError("JMA archive does not cover the requested slot")
    return stamps, values


def read_cloud(path):
    if not 4 < path.stat().st_size <= MAX_CLOUD_BYTES:
        raise ValueError("Cloud file exceeds size limit")
    payload = path.read_bytes()
    try:
        size, = struct.unpack_from("<I", payload)
        if not 0 < size < 65536:
            raise ValueError("Invalid cloud header size")
        _, header = decode_clouds(payload)
        observed = datetime.fromisoformat(header["observed"])
        wind = header["wind"]
        span, depth = header["span"], header["cloud_depth_max_m"]
        if not (isinstance(wind, list) and len(wind) == 3
                and all(isinstance(pair, list) and len(pair) == 2 for pair in wind)):
            raise ValueError("Invalid cloud wind vectors")
        numbers = [span, depth, *(value for pair in wind for value in pair)]
        if (observed.utcoffset() is None or type(header["size"]) is not int or not 1 <= header["size"] <= 4096
                or any(type(value) not in (int, float) for value in numbers)
                or not np.isfinite(np.asarray(numbers, dtype=float)).all() or span <= 0 or depth <= 0):
            raise ValueError("Invalid cloud grid metadata")
        return payload, int(observed.timestamp())
    except (struct.error, KeyError, TypeError, OverflowError) as error:
        raise ValueError("Invalid cloud grid") from error
