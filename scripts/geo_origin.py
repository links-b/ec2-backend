"""Origin and scale for the Tokyo raster and local map projection."""
import math

LAT, LON = 35.68124, 139.76713
RADIUS = 6378137 * math.cos(math.radians(LAT))
