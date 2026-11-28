"""Origin and scale for the Tokyo raster and local map projection."""
import math

LAT, LON = 35.68124, 139.76713
EARTH_RADIUS = 6_378_137
RADIUS = EARTH_RADIUS * math.cos(math.radians(LAT))
WEST, NORTH = -180_000, -170_000
WORLD = 300_000
