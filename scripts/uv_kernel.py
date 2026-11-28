"""Relative UV reach at fixed 1 m ground cells, using the urban geometry."""
import warp as wp

from gi_kernel import Atmosphere, cosine_direction, material_class, sunlight_transmission, trace


@wp.func
def facade_uv_reflectance(category: int, normal: wp.vec3):
    wall = float(0.13)
    if category == 1:
        wall = 0.07
    elif category == 3:
        wall = 0.23
    return wp.lerp(wall, 0.12, wp.clamp(normal[1], 0.0, 1.0))


@wp.func
def can_see_sun(mesh: wp.uint64, point: wp.vec3, sun: wp.vec3):
    test = wp.mesh_query_ray(mesh, point, sun, 12000.0)
    return not test.result


@wp.func
def urban_uv(mesh: wp.uint64, classes: wp.array(dtype=wp.uint8), sun: wp.vec3,
             point: wp.vec3, beam: float):
    elevation = sun[1]
    # An open, clear sky at the same sun elevation is the 100% reference.
    direct_share = 0.62 * wp.smoothstep(0.01, 0.65, elevation)
    diffuse_share = 1.0 - direct_share
    diffuse = diffuse_share * (0.30 + 0.70 * wp.sqrt(beam))
    if mesh == wp.uint64(0):
        return wp.uint8(wp.round(100.0 * (direct_share * beam + diffuse)))
    reach = float(0.0)
    if can_see_sun(mesh, point, sun):
        reach = direct_share * beam

    reflected_and_sky = float(0.0)
    vertical = wp.vec3(0.0, 1.0, 0.0)
    # Stratified cosine-weighted sky directions are shared across adjacent cells.
    for probe in range(16):
        u = (float(probe) + 0.5) / 16.0
        phase = float(probe) * 0.61803398875
        v = phase - wp.floor(phase)
        ray = cosine_direction(vertical, u, v)
        hit = trace(mesh, point, ray, 3000.0)
        if hit.face < 0:
            reflected_and_sky += diffuse
        else:
            category = material_class(classes, hit.face)
            reflectance = facade_uv_reflectance(category, hit.normal)
            incoming = diffuse * (0.45 + 0.55 * wp.max(0.0, hit.normal[1]))
            incident_angle = wp.dot(hit.normal, sun)
            if incident_angle > 0.0:
                facade_point = point + ray * hit.t + hit.normal * 0.12
                if can_see_sun(mesh, facade_point, sun):
                    incoming += direct_share * beam * incident_angle / wp.max(0.10, elevation)
            reflected_and_sky += reflectance * incoming
    reach += reflected_and_sky / 16.0
    return wp.uint8(wp.clamp(wp.round(reach * 100.0), 0.0, 150.0))


@wp.kernel
def uv_cells(mesh: wp.uint64, classes: wp.array(dtype=wp.uint8), atmosphere: Atmosphere,
             west: float, north: float, row_offset: int, out: wp.array2d(dtype=wp.uint8)):
    row, col = wp.tid()
    x = west + float(col) + 0.5
    z = north + float(row + row_offset) + 0.5
    point = wp.vec3(x, -0.25, z)
    vertical = wp.vec3(0.0, 1.0, 0.0)
    overhead = wp.mesh_query_ray(mesh, point, vertical, 650.0)
    if overhead.result:
        out[row, col] = wp.uint8(255)  # The cell lies under a PLATEAU building footprint.
        return
    elevation = atmosphere.sun[1]
    if elevation <= 0.0:
        out[row, col] = wp.uint8(0)
        return
    beam = sunlight_transmission(atmosphere, point)
    out[row, col] = urban_uv(mesh, classes, atmosphere.sun, point, beam)
