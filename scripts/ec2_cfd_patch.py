"""Solve one nested CFD patch identically in the archive and in Lambda."""

from base64 import b64encode
from functools import lru_cache
from hashlib import sha256
import math
from pathlib import Path
import re
import struct

import numpy as np

from ec2_cfd import solve
from ec2_grid import INTERVAL
from geo_origin import WORLD

CELL = 8
CORE = 128
HALO = 24
BLEND = 8
SIDE = CORE + 2 * HALO
PATCH_SIZE = CORE + 2 * BLEND
PLATEAU_NODATA = -32768
MAX_ROOF_M = 900  # ec2_cfd_tile launches rays at this elevation.
MAX_STEPS = 20
MAX_WIND = 125
JOB = struct.Struct("<4s32siiqBddd")
RESULT = struct.Struct("<4s32sBdd")
JOB_BYTES = JOB.size + SIDE**2 * 4
RESULT_BYTES = RESULT.size + PATCH_SIZE**2 * 2
KEY = re.compile(r"v1/jobs/(\d{10})/([0-9]{1,5})-([0-9]{1,5})-([a-f0-9]{64})\.bin", re.ASCII)


@lru_cache(maxsize=1)
def revision():
    here = Path(__file__).resolve()
    sources = ("ec2_cfd.py", "ec2_grid.py", "geo_origin.py")
    digest = sha256(here.read_bytes())
    for name in sources:
        digest.update(here.with_name(name).read_bytes())
    return digest.digest()


def checksum(body):
    return b64encode(sha256(body).digest()).decode("ascii")


def solve_patch(task, roofs, wind, steps):
    row, col = task
    east, south, vertical = wind
    layers = max(24, int(np.ceil(roofs.max() / CELL)) + 8)
    for limit in (180, 400):
        try:
            result = solve(roofs, east, south, background_vertical=vertical, cell_m=CELL,
                           layers=layers, steps=steps, pressure_iterations=limit)
        except RuntimeError:
            continue
        if result.final_divergence_rms <= max(1e-5, result.initial_divergence_rms * .01):
            cut = slice(HALO - BLEND, HALO + CORE + BLEND)
            diagnostics = result.initial_divergence_rms, result.final_divergence_rms
            return (row - BLEND, col - BLEND), result.vertical_mm_s[cut, cut].copy(), diagnostics
    return task, None, "continuity"


def job_key(stamp, task, digest):
    row, col = task
    return f"v1/jobs/{stamp}/{row}-{col}-{digest.hex()}.bin"


def result_key(key):
    return key.replace("/jobs/", "/results/", 1)


def pack_job(task, roofs, wind, stamp, steps):
    data = np.ascontiguousarray(roofs, dtype="<f4")
    if data.shape != (SIDE, SIDE):
        raise ValueError("unexpected CFD roof shape")
    return JOB.pack(b"CFD1", revision(), *task, stamp, steps, *wind) + data.tobytes()


def unpack_job(body, key):
    match = KEY.fullmatch(key)
    digest = sha256(body).digest()
    if len(body) != JOB_BYTES or not match or match[4] != digest.hex():
        raise ValueError("invalid CFD job identity")
    magic, code, row, col, stamp, steps, *wind = JOB.unpack_from(body)
    task = row, col
    roofs = np.frombuffer(body, dtype="<f4", offset=JOB.size).reshape(SIDE, SIDE)
    if (magic != b"CFD1" or code != revision() or key != job_key(stamp, task, digest)
            or stamp % INTERVAL or any(v < 0 or v % CORE or (v + CORE) * CELL > WORLD for v in task)
            or not 1 <= steps <= MAX_STEPS or not all(math.isfinite(v) and abs(v) <= MAX_WIND for v in wind)
            or not np.isfinite(roofs).all() or roofs.min() < 0 or not 0 < roofs.max() <= MAX_ROOF_M):
        raise ValueError("invalid CFD job inputs")
    return task, roofs, wind, steps, digest


def pack_result(digest, patch):
    _, wind, diag = patch
    if diag == "continuity":
        return RESULT.pack(b"CFD1", digest, 0, 0, 0)
    if wind is None or wind.shape != (PATCH_SIZE, PATCH_SIZE) or wind.dtype != np.dtype("<i2"):
        raise ValueError("invalid CFD result shape")
    return RESULT.pack(b"CFD1", digest, 1, *diag) + wind.tobytes()


def unpack_result(body, task, digest):
    if len(body) not in (RESULT.size, RESULT_BYTES):
        raise ValueError("unexpected CFD result size")
    magic, consumed, solved, before, after = RESULT.unpack_from(body)
    if magic != b"CFD1" or consumed != digest:
        raise ValueError("CFD result does not match its job")
    if solved == 0 and len(body) == RESULT.size and before == after == 0:
        return task, None, "continuity"
    if (solved != 1 or len(body) != RESULT_BYTES or not math.isfinite(before) or not math.isfinite(after)
            or before < 0 or not 0 <= after <= max(1e-5, before * .01)):
        raise ValueError("invalid CFD continuity diagnostics")
    row, col = task
    wind = np.frombuffer(body, dtype="<i2", offset=RESULT.size).reshape(PATCH_SIZE, PATCH_SIZE).copy()
    return (row - BLEND, col - BLEND), wind, (before, after)
