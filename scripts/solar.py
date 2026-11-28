"""NOAA fractional-year solar calculations in local east/up/south axes."""
from datetime import datetime
import math


def solar_position(when, latitude, longitude):
    minutes = when.hour * 60 + when.minute + when.second / 60
    days = datetime(when.year, 12, 31).timetuple().tm_yday
    angle = 2 * math.pi / days * (when.timetuple().tm_yday - 1 + (minutes / 60 - 12) / 24)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(angle) - 0.032077 * math.sin(angle)
                   - 0.014615 * math.cos(2 * angle) - 0.040849 * math.sin(2 * angle))
    dec = (0.006918 - 0.399912 * math.cos(angle) + 0.070257 * math.sin(angle)
           - 0.006758 * math.cos(2 * angle) + 0.000907 * math.sin(2 * angle)
           - 0.002697 * math.cos(3 * angle) + 0.00148 * math.sin(3 * angle))
    lat = math.radians(latitude)
    ha = math.radians((minutes + eq + 4 * longitude) / 4 - 180)
    east = -math.cos(dec) * math.sin(ha)
    up = math.sin(lat) * math.sin(dec) + math.cos(lat) * math.cos(dec) * math.cos(ha)
    south = math.sin(lat) * math.cos(dec) * math.cos(ha) - math.cos(lat) * math.sin(dec)
    return east, up, south
