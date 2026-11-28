"""Coordinate conversion for the Tokyo 1 m raster."""
import math

from geo_origin import EARTH_RADIUS, LAT, LON, RADIUS
from regional_store import NORTH, WEST

LOCAL_CRS = "tokyo-local-mercator-v1"
ORIGIN_Y = math.asinh(math.tan(math.radians(LAT)))


def project(lon, lat):
    """Convert WGS84 longitude, latitude into local east and south metres."""
    if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 < lat < 90):
        raise ValueError("Invalid WGS84 coordinate")
    return (RADIUS * math.radians(lon - LON),
            RADIUS * (ORIGIN_Y - math.asinh(math.tan(math.radians(lat)))))


def unproject(east, south):
    return (LON + math.degrees(east / RADIUS),
            math.degrees(math.atan(math.sinh(ORIGIN_Y - south / RADIUS))))


def raster_cell(lon, lat):
    east, south = project(lon, lat)
    return math.floor(south - NORTH), math.floor(east - WEST)


def cell_center(row, col):
    return unproject(WEST + col + .5, NORTH + row + .5)
