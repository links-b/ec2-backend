"""Wire metadata shared by the Lambda catalog and the EC2 raster service."""

from ec2_geo import LOCAL_CRS, unproject
from geo_origin import EARTH_RADIUS, LAT, LON, NORTH, RADIUS, WEST, WORLD

INTERVAL = 1800
LAYERS = {
    "uv": {"dtype": "|u1", "bytes_per_cell": 1, "units": "%", "nodata": 255},
    "wind": {"dtype": "<i2", "bytes_per_cell": 2, "units": "mm/s", "nodata": -32768},
    "solar": {"dtype": "<i2", "bytes_per_cell": 2, "units": "W/m²", "nodata": -32768},
}
LAYER_DESCRIPTIONS = {
    "uv": {"meaning": "modeled_uv_relative_to_clear_open_sky_at_same_sun_angle", "unit": "percent"},
    "solar": {"meaning": "modeled_direct_shortwave_on_a_horizontal_surface", "unit": "W/m2"},
    "wind": {"meaning": "modeled_vertical_air_velocity", "unit": "mm/s", "height_agl_m": 10, "positive": "up"},
}


def grid_metadata():
    west, south = unproject(WEST, NORTH + WORLD)
    east, north = unproject(WEST + WORLD, NORTH)
    return {
        "crs": LOCAL_CRS, "geographic_crs": "OGC:CRS84", "geographic_axis_order": ["longitude", "latitude"],
        "projection": "scaled_spherical_mercator", "projection_origin_wgs84": [LON, LAT],
        "earth_radius_m": EARTH_RADIUS, "projected_radius_m": RADIUS, "local_axes": ["east", "south"],
        "origin_m": [WEST, NORTH], "cell_m": 1, "raster_shape": [WORLD, WORLD],
        "cell_registration": "center", "bounds_wgs84": [west, south, east, north],
        "slot_interval_s": INTERVAL,
        "layers": {name: {**info, **LAYER_DESCRIPTIONS[name]} for name, info in LAYERS.items()},
    }
