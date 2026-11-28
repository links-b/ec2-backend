"""Rolling five-minute regional map snapshots."""
from contextlib import closing
from pathlib import Path
import sqlite3
import time
import zlib

import numpy as np

from geo_origin import NORTH as NORTH, WEST as WEST, WORLD

DIRECTORY = Path("data/regional")
DB = DIRECTORY / "maps.sqlite3"
CELL = 100
SIZE = WORLD // CELL
DETAIL_CELL = 1
FORCING_STEP = 20_000
FORCING_SIZE = SIZE * CELL // FORCING_STEP + 1
INTERVAL = 300
SLOT_COUNT = 24 * 3600 // INTERVAL
CONVECTION_LIMIT = 0.10
LAYERS = {"uv", "convection"}


def current_slot(value=None):
    return int(time.time() if value is None else value) // INTERVAL * INTERVAL


def oldest_slot(now):
    return now - (SLOT_COUNT - 1) * INTERVAL


def open_writer():
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=15)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS regional_frames (
        stamp INTEGER PRIMARY KEY,
        uv BLOB NOT NULL,
        convection BLOB NOT NULL,
        cloud_observed TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS regional_clouds (
        digest TEXT PRIMARY KEY,
        payload BLOB NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS regional_fields (
        stamp INTEGER PRIMARY KEY REFERENCES regional_frames(stamp) ON DELETE CASCADE,
        forcing BLOB NOT NULL,
        cloud_digest TEXT REFERENCES regional_clouds(digest)
    )""")
    return db


def prune(db, now):
    with db:
        db.execute("DELETE FROM regional_frames WHERE stamp < ?", (oldest_slot(now),))
        db.execute("""DELETE FROM regional_clouds WHERE NOT EXISTS
            (SELECT 1 FROM regional_fields WHERE cloud_digest = digest)""")


def write_frame(db, stamp, uv, convection, observed, forcing, cloud, now):
    if (stamp % INTERVAL or uv.shape != (SIZE, SIZE) or convection.shape != uv.shape
            or uv.dtype != np.uint8 or convection.dtype != np.dtype("<i2")):
        raise ValueError("Invalid regional snapshot")
    if oldest_slot(now) <= stamp <= now:
        compressed = zlib.compress(uv, 1), zlib.compress(convection, 1)
        coefficients = zlib.compress(forcing.astype("<f4", copy=False), 1)
        digest, payload = cloud
        with db:
            db.execute("DELETE FROM regional_frames WHERE stamp < ?", (oldest_slot(now),))
            if digest is not None:
                db.execute("INSERT OR IGNORE INTO regional_clouds VALUES (?, ?)", (digest, payload))
            db.execute("INSERT OR REPLACE INTO regional_frames VALUES (?, ?, ?, ?)",
                       (stamp, *compressed, observed))
            db.execute("INSERT OR REPLACE INTO regional_fields VALUES (?, ?, ?)", (stamp, coefficients, digest))


def read_frame(layer, stamp):
    if layer not in LAYERS:
        raise ValueError("Unknown regional layer")
    if not DB.is_file():
        return None
    with closing(sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute(
            f"SELECT {layer}, cloud_observed FROM regional_frames WHERE stamp = ?", (stamp,)
        ).fetchone()
    if row is None:
        return None
    pixels = np.frombuffer(zlib.decompress(row[0]), dtype="u1" if layer == "uv" else "<i2").reshape(SIZE, SIZE)
    return pixels, row[1]


def read_inputs(stamp):
    if not DB.is_file():
        return None
    with closing(sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'regional_fields'").fetchone() is None:
            return None
        row = db.execute("""SELECT forcing, cloud_digest, payload, cloud_observed
            FROM regional_fields JOIN regional_frames USING (stamp)
            LEFT JOIN regional_clouds ON digest = cloud_digest WHERE stamp = ?""", (stamp,)).fetchone()
    if row is None:
        return None
    coefficients = np.frombuffer(zlib.decompress(row[0]), dtype="<f4").reshape(FORCING_SIZE, FORCING_SIZE, 5)
    return coefficients, (row[1], row[2]), row[3]
