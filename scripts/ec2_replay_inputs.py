#!/usr/bin/env python3
"""Freeze one exact 24-hour window of archived forcing and cloud observations."""
import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import zlib

import numpy as np

from ec2_format import INTERVAL, current_slot, name_at, oldest_slot
from regional_store import DB, FORCING_SIZE


def export(database, directory, end):
    stamps = list(range(oldest_slot(end), end + INTERVAL, INTERVAL))
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT stamp, forcing, payload FROM regional_fields
            LEFT JOIN regional_clouds ON digest = cloud_digest
            WHERE stamp BETWEEN ? AND ? AND stamp % ? = 0 ORDER BY stamp
        """, (stamps[0], stamps[-1], INTERVAL)).fetchall()
    if [row[0] for row in rows] != stamps:
        raise ValueError("The input archive does not have all 48 half-hour slots")
    directory.mkdir()
    for stamp, forcing, cloud in rows:
        coefficients = np.frombuffer(zlib.decompress(forcing), dtype="<f4").reshape(FORCING_SIZE, FORCING_SIZE, 5)
        np.savez(directory / f"{name_at(stamp)}.npz", forcing=coefficients,
                 cloud=np.frombuffer(cloud or b"", dtype="u1"))
    print(f"{directory}: {len(rows)} exact time slots, {sum(bool(row[2]) for row in rows)} with satellite clouds")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--db", type=Path, default=DB)
    parser.add_argument("--end", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    export(args.db, args.directory, current_slot(args.end.timestamp()))


if __name__ == "__main__":
    main()
