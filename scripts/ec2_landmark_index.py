"""Build a small spatial lookup for verified landmark searches."""

import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

LANDMARK_CATEGORY = """(category IN ('leisure/park', 'leisure/garden', 'amenity/place_of_worship',
                                     'natural/peak', 'man_made/tower')
                      OR category LIKE 'historic/%'
                      OR category IN ('tourism/attraction', 'tourism/museum', 'tourism/viewpoint',
                                      'tourism/gallery', 'tourism/zoo', 'tourism/aquarium'))"""


def populate_landmark_index(database, places="places"):
    database.execute("CREATE VIRTUAL TABLE landmark_positions USING rtree(id, west, east, south, north)")
    database.execute(f"""
        INSERT INTO landmark_positions
        SELECT id, lon, lon, lat, lat FROM {places}
        WHERE lon IS NOT NULL AND lat IS NOT NULL AND {LANDMARK_CATEGORY}
    """)


def build_cache(source, cache):
    source = source.resolve(strict=True)
    cache.mkdir(parents=True, exist_ok=True)
    destination = cache / f"{source.name}.sqlite3"
    with TemporaryDirectory(dir=cache) as scratch:
        staging = Path(scratch) / destination.name
        with closing(sqlite3.connect(staging, uri=True)) as db:
            uri = (source / "places.sqlite3").as_uri() + "?mode=ro&immutable=1"
            db.execute("ATTACH DATABASE ? AS source", (uri,))
            populate_landmark_index(db, "source.places")
            db.commit()
        os.replace(staging, destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    print(build_cache(args.source, args.cache))


if __name__ == "__main__":
    main()
