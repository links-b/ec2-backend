"""Compute all regional map cells on CUDA in one pass per time slot."""
import warp as wp

from gi_kernel import Atmosphere, sunlight_transmission
from uv_kernel import can_see_sun, urban_uv


@wp.func
def direct_solar_irradiance(mesh: wp.uint64, point: wp.vec3, sun: wp.vec3, cloud_transmission: float):
    if mesh != wp.uint64(0) and not can_see_sun(mesh, point, sun):
        return wp.int16(0)
    height = wp.clamp(sun[1], 0.0, 1.0)
    altitude_deg = wp.asin(height) * 57.295779513
    air_mass = 1.0 / (height + 0.50572 * wp.pow(altitude_deg + 6.07995, -1.6364))
    clear_beam = 1361.0 * wp.pow(0.7, wp.pow(air_mass, 0.678))
    return wp.int16(wp.round(clear_beam * height * cloud_transmission))


@wp.kernel
def regional_cells(mesh: wp.uint64, classes: wp.array(dtype=wp.uint8), bounds: wp.vec4,
                   atmosphere: Atmosphere, sky: wp.array2d(dtype=wp.vec4),
                   wind: wp.array2d(dtype=float), forcing_step: float,
                   forcing_west: float, forcing_north: float, west: float, north: float,
                   cell: float, row_offset: int, mode: int,
                   uv: wp.array2d(dtype=wp.uint8), convection: wp.array2d(dtype=wp.int16),
                   solar: wp.array2d(dtype=wp.int16)):
    row, col = wp.tid()
    x = west + (float(col) + 0.5) * cell
    z = north + (float(row + row_offset) + 0.5) * cell
    u, v = (x - forcing_west) / forcing_step, (z - forcing_north) / forcing_step
    if u < 0.0 or v < 0.0 or u >= float(sky.shape[1] - 1) or v >= float(sky.shape[0] - 1):
        uv[row, col] = wp.uint8(255)
        convection[row, col] = wp.int16(-32768)
        if mode == 4:
            solar[row, col] = wp.int16(-32768)
        return
    ix, iz = int(wp.floor(u)), int(wp.floor(v))
    fx, fz = u - float(ix), v - float(iz)
    if mode == 0 or mode == 2 or mode == 4:
        velocity = wp.lerp(wp.lerp(wind[iz, ix], wind[iz, ix + 1], fx),
                           wp.lerp(wind[iz + 1, ix], wind[iz + 1, ix + 1], fx), fz)
        convection[row, col] = wp.int16(wp.round(wp.clamp(velocity * 1000.0, -32767.0, 32767.0)))
    if mode == 2:
        return
    sun_cloud = wp.lerp(wp.lerp(sky[iz, ix], sky[iz, ix + 1], fx),
                        wp.lerp(sky[iz + 1, ix], sky[iz + 1, ix + 1], fx), fz)
    sun = wp.normalize(wp.vec3(sun_cloud[0], sun_cloud[1], sun_cloud[2]))
    point = wp.vec3(x, -0.25, z)
    geometry = wp.uint64(0)
    if mesh != wp.uint64(0) and bounds[0] <= x and x <= bounds[2] and bounds[1] <= z and z <= bounds[3]:
        geometry = mesh
        overhead = wp.mesh_query_ray(mesh, point, wp.vec3(0.0, 1.0, 0.0), 650.0)
        if overhead.result:
            uv[row, col] = wp.uint8(255)
            if mode == 3:
                convection[row, col] = wp.int16(-32768)
            if mode == 4:
                solar[row, col] = wp.int16(-32768)
            return
    if sun[1] <= 0.0:
        uv[row, col] = wp.uint8(0)
        if mode == 3:
            convection[row, col] = wp.int16(0)
        if mode == 4:
            solar[row, col] = wp.int16(0)
        return
    local = atmosphere
    local.sun = sun
    beam = float(1.0)
    if local.cloud_depth_max_m > 0.0:
        beam = sunlight_transmission(local, point)
    else:
        beam = wp.exp(-1.6 * sun_cloud[3] / (0.45 + 0.55 * sun[1]))
    if mode == 3:
        convection[row, col] = direct_solar_irradiance(geometry, point, sun, beam)
    else:
        uv[row, col] = urban_uv(geometry, classes, sun, point, beam)
        if mode == 4:
            solar[row, col] = direct_solar_irradiance(geometry, point, sun, beam)


@wp.kernel
def regional_uv_points(mesh: wp.uint64, classes: wp.array(dtype=wp.uint8), bounds: wp.vec4,
                       atmosphere: Atmosphere, sky: wp.array2d(dtype=wp.vec4),
                       forcing_step: float, west: float, north: float,
                       coords: wp.array(dtype=wp.vec2), out: wp.array(dtype=wp.uint8)):
    i = wp.tid()
    x = coords[i][0]
    z = coords[i][1]
    u = (x - west) / forcing_step
    v = (z - north) / forcing_step
    out[i] = wp.uint8(255)
    if u < 0.0 or v < 0.0 or u >= float(sky.shape[1] - 1) or v >= float(sky.shape[0] - 1):
        return
    ix, iz = int(wp.floor(u)), int(wp.floor(v))
    fx, fz = u - float(ix), v - float(iz)
    sun_cloud = wp.lerp(wp.lerp(sky[iz, ix], sky[iz, ix + 1], fx),
                        wp.lerp(sky[iz + 1, ix], sky[iz + 1, ix + 1], fx), fz)
    sun = wp.normalize(wp.vec3(sun_cloud[0], sun_cloud[1], sun_cloud[2]))
    point = wp.vec3(x, -0.25, z)
    geometry = wp.uint64(0)
    if mesh != wp.uint64(0) and bounds[0] <= x and x <= bounds[2] and bounds[1] <= z and z <= bounds[3]:
        geometry = mesh
        hit = wp.mesh_query_ray(mesh, point, wp.vec3(0.0, 1.0, 0.0), 650.0)
        if hit.result:
            return
    if sun[1] <= 0.0:
        out[i] = wp.uint8(0)
        return
    local = atmosphere
    local.sun = sun
    beam = wp.exp(-1.6 * sun_cloud[3] / (0.45 + 0.55 * sun[1]))
    if local.cloud_depth_max_m > 0.0:
        beam = sunlight_transmission(local, point)
    out[i] = urban_uv(geometry, classes, sun, point, beam)
