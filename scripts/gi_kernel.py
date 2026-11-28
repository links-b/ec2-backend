"""CUDA ray generation and lighting for the Tokyo viewer."""
import warp as wp


@wp.struct
class Grid:
    pixels: wp.array(dtype=wp.uint8)
    width: int
    height: int
    west: float
    north: float
    step: float


@wp.struct
class UVGrid:
    pixels: wp.array(dtype=wp.uint8)
    size: int
    west: float
    north: float
    step: float


@wp.struct
class Atmosphere:
    clouds: Grid
    cloud_depth_max_m: float
    sun: wp.vec3
    daylight: float
    direct: float
    low_drift: wp.vec2
    mid_drift: wp.vec2
    high_drift: wp.vec2
    shadows: int
    visible: int


@wp.struct
class Hit:
    t: float
    normal: wp.vec3
    ground: bool
    face: int


@wp.func
def trace(mesh: wp.uint64, origin: wp.vec3, direction: wp.vec3, limit: float):
    hit = Hit()
    hit.t = limit
    hit.normal = wp.vec3(0.0, 1.0, 0.0)
    hit.ground = False
    hit.face = -1
    if direction[1] < -0.00001:
        floor_t = (-0.4 - origin[1]) / direction[1]
        if floor_t > 0.0 and floor_t < limit:
            hit.t = floor_t
            hit.ground = True
    if mesh != wp.uint64(0):
        result = wp.mesh_query_ray(mesh, origin, direction, hit.t)
        if result.result:
            hit.t = result.t
            hit.normal = wp.normalize(result.normal)
            if wp.dot(hit.normal, direction) > 0.0:
                hit.normal = -hit.normal
            hit.ground = False
            hit.face = result.face
    return hit


@wp.func
def texel(grid: Grid, x: int, y: int, channel: int):
    return float(grid.pixels[(y * grid.width + x) * 4 + channel]) * (1.0 / 255.0)


@wp.func
def sample_grid(grid: Grid, position: wp.vec2, channel: int, fallback: float):
    fx = (position[0] - grid.west) / grid.step - 0.5
    fy = (position[1] - grid.north) / grid.step - 0.5
    x = int(wp.floor(fx))
    y = int(wp.floor(fy))
    if x < 0 or y < 0 or x + 1 >= grid.width or y + 1 >= grid.height:
        return fallback
    u = fx - float(x)
    v = fy - float(y)
    a = wp.lerp(texel(grid, x, y, channel), texel(grid, x + 1, y, channel), u)
    b = wp.lerp(texel(grid, x, y + 1, channel), texel(grid, x + 1, y + 1, channel), u)
    return wp.lerp(a, b, v)


@wp.func
def cloud_shift(atmos: Atmosphere, layer: int):
    shift = atmos.low_drift
    if layer == 1:
        shift = atmos.mid_drift
    if layer == 2:
        shift = atmos.high_drift
    return shift


@wp.func
def cloud_height(layer: int):
    if layer == 0:
        return 1100.0
    if layer == 1:
        return 3300.0
    return 7200.0


@wp.func
def cloud_path_depth(atmos: Atmosphere, origin: wp.vec3, ray: wp.vec3,
                     limit: float, layer: int):
    if atmos.cloud_depth_max_m <= 0.0 or wp.abs(ray[1]) < 0.01:
        return 0.0
    top = cloud_height(layer)
    top_distance = (top - origin[1]) / ray[1]
    shift = cloud_shift(atmos, layer)
    near_top = origin + ray * wp.clamp(top_distance, 0.0, limit)
    depth_m = atmos.cloud_depth_max_m * sample_grid(
        atmos.clouds, wp.vec2(near_top[0], near_top[2]) - shift, 3, 0.0)
    if depth_m <= 0.0:
        return 0.0
    base_distance = (wp.max(80.0, top - depth_m) - origin[1]) / ray[1]
    enter = wp.max(0.0, wp.min(top_distance, base_distance))
    leave = wp.min(limit, wp.max(top_distance, base_distance))
    distance = leave - enter
    if distance <= 0.0:
        return 0.0
    # Sample the density and local cloud base along the slant path.
    optical_depth = float(0.0)
    for i in range(2):
        point = origin + ray * (enter + distance * (0.25 + 0.5 * float(i)))
        column = wp.vec2(point[0], point[2]) - shift
        local_depth = atmos.cloud_depth_max_m * sample_grid(atmos.clouds, column, 3, 0.0)
        if point[1] >= wp.max(80.0, top - local_depth):
            optical_depth += sample_grid(atmos.clouds, column, layer, 0.0)
    return optical_depth * distance * 0.00065


@wp.func
def sunlight_transmission(atmos: Atmosphere, point: wp.vec3):
    if atmos.shadows == 0 or atmos.sun[1] <= 0.01:
        return 1.0
    optical_depth = float(0.0)
    for layer in range(3):
        optical_depth += cloud_path_depth(atmos, point, atmos.sun, 240000.0, layer)
    return wp.exp(-optical_depth)


@wp.func
def tangent(normal: wp.vec3):
    axis = wp.vec3(0.0, 1.0, 0.0)
    if wp.abs(normal[1]) > 0.97:
        axis = wp.vec3(1.0, 0.0, 0.0)
    return wp.normalize(wp.cross(axis, normal))


@wp.func
def cosine_direction(normal: wp.vec3, u: float, v: float):
    x = tangent(normal)
    y = wp.cross(normal, x)
    angle = 6.28318530718 * v
    radius = wp.sqrt(u)
    return x * (radius * wp.cos(angle)) + y * (radius * wp.sin(angle)) + normal * wp.sqrt(1.0 - u)


@wp.func
def direct_light(mesh: wp.uint64, atmos: Atmosphere, point: wp.vec3,
                 normal: wp.vec3, sun: wp.vec3):
    n_dot_l = wp.dot(normal, sun)
    if atmos.direct <= 0.0 or n_dot_l <= 0.0:
        return wp.vec3(0.0)
    if mesh != wp.uint64(0):
        shadow = wp.mesh_query_ray(mesh, point + normal * 0.15, sun, 22000.0)
        if shadow.result:
            return wp.vec3(0.0)
    return wp.vec3(2.5, 2.29, 1.98) * (atmos.direct * n_dot_l * sunlight_transmission(atmos, point))


@wp.func
def sky(atmos: Atmosphere, direction: wp.vec3):
    elevation = wp.clamp(direction[1], 0.0, 1.0)
    daylight = wp.lerp(wp.vec3(0.56, 0.67, 0.81), wp.vec3(0.36, 0.56, 0.91), elevation)
    return daylight * (0.53 * atmos.daylight) + wp.vec3(0.018, 0.025, 0.046)


@wp.func
def material_class(classes: wp.array(dtype=wp.uint8), face: int):
    if face >= 0 and face < classes.shape[0]:
        return int(classes[face])
    return 0


@wp.func
def surface(hit: Hit, atlas: Grid, point: wp.vec3, classes: wp.array(dtype=wp.uint8)):
    if hit.ground:
        pos = wp.vec2(point[0], point[2])
        red = sample_grid(atlas, pos, 0, 0.83)
        green = sample_grid(atlas, pos, 1, 0.86)
        blue = sample_grid(atlas, pos, 2, 0.88)
        return wp.vec3(wp.pow(red, 2.2), wp.pow(green, 2.2), wp.pow(blue, 2.2))
    weight = wp.clamp(hit.normal[1], 0.0, 1.0)
    facade = wp.vec3(0.48, 0.51, 0.55)
    category = material_class(classes, hit.face)
    if category == 1:
        facade = wp.vec3(0.28, 0.25, 0.23)
    elif category == 3:
        facade = wp.vec3(0.62, 0.68, 0.73)
    return wp.lerp(facade, wp.vec3(0.79, 0.77, 0.73), weight)


@wp.func
def uv_map_value(grid: UVGrid, point: wp.vec3):
    x = int(wp.floor((point[0] - grid.west) / grid.step))
    z = int(wp.floor((point[2] - grid.north) / grid.step))
    if x < 0 or z < 0 or x >= grid.size or z >= grid.size:
        return 255
    return int(grid.pixels[z * grid.size + x])


@wp.func
def uv_palette(value: int):
    percentage = wp.min(1.0, float(value) / 100.0)
    blue = wp.vec3(0.32, 0.46, 0.87)
    teal = wp.vec3(0.16, 0.73, 0.69)
    yellow = wp.vec3(1.0, 0.83, 0.32)
    red = wp.vec3(0.94, 0.29, 0.18)
    palette = wp.lerp(blue, teal, wp.clamp(percentage * 3.0, 0.0, 1.0))
    palette = wp.lerp(palette, yellow, wp.clamp(percentage * 3.0 - 1.0, 0.0, 1.0))
    palette = wp.lerp(palette, red, wp.clamp(percentage * 3.0 - 2.0, 0.0, 1.0))
    return palette


@wp.func
def cartographic_surface(atlas: Grid, uv: UVGrid, convection: UVGrid, layer: int, point: wp.vec3):
    position = wp.vec2(point[0], point[2])
    base = wp.vec3(sample_grid(atlas, position, 0, 0.93),
                   sample_grid(atlas, position, 1, 0.94),
                   sample_grid(atlas, position, 2, 0.93))
    tint = base
    weight = float(0.0)
    if layer == 1:
        uv_value = uv_map_value(uv, point)
        if uv_value != 255:
            tint = uv_palette(uv_value)
            weight = 0.70
    if layer == 2 and convection.size > 0:
        value = uv_map_value(convection, point)
        if value != 255:
            amount = (float(value) - 127.0) / 127.0
            tint = wp.vec3(0.18, 0.46, 0.88)
            if amount > 0.0:
                tint = wp.vec3(0.92, 0.26, 0.09)
            weight = 0.77 * wp.abs(amount)
    # Preserve the road strokes while painting the fields over their surroundings.
    luminance = wp.dot(base, wp.vec3(0.2126, 0.7152, 0.0722))
    return wp.lerp(base, tint * (0.18 + 0.82 * luminance), weight)


@wp.func
def visible_clouds(atmos: Atmosphere, origin: wp.vec3, direction: wp.vec3,
                   limit: float, background: wp.vec3):
    if atmos.visible == 0 or wp.abs(direction[1]) < 0.00001:
        return background
    result = background
    cloud_color = wp.vec3(1.05, 1.06, 1.1) * atmos.daylight + wp.vec3(0.04, 0.055, 0.077)
    for index in range(3):
        layer = index
        if direction[1] > 0.0:
            layer = 2 - index
        depth = cloud_path_depth(atmos, origin, direction, limit, layer)
        opacity = 1.0 - wp.exp(-depth)
        result = wp.lerp(result, cloud_color, opacity)
    return result


@wp.func
def display_byte(value: float):
    return wp.uint8(wp.clamp(wp.pow(1.0 - wp.exp(-1.55 * wp.max(0.0, value)), 1.0 / 2.2), 0.0, 1.0) * 255.0)


@wp.kernel
def render_frame(mesh: wp.uint64, classes: wp.array(dtype=wp.uint8),
                 atlas: Grid, uv: UVGrid, convection: UVGrid, atmos: Atmosphere,
                 eye: wp.vec3, forward: wp.vec3, right: wp.vec3, up: wp.vec3,
                 half_height: float, width: int, height: int, first_row: int, row_stride: int,
                 samples: int, sample_index: int, seed: int, bounces: int, cartographic: bool,
                 orthographic: bool, layer: int,
                 accumulation: wp.array(dtype=wp.vec3), output: wp.array2d(dtype=wp.uint8),
                 guides: wp.array(dtype=wp.uint32)):
    index = wp.tid()
    x = index % width
    y = first_row + (index // width) * row_stride
    if cartographic:
        dx = (2.0 * (float(x) + 0.5) - float(width)) / float(height)
        dy = 1.0 - 2.0 * (float(y) + 0.5) / float(height)
        offset = half_height * (right * dx + up * dy)
        ray_origin = eye
        ray = forward + offset
        if orthographic:
            ray_origin += offset
            ray = forward
        t = (-0.4 - ray_origin[1]) / wp.min(ray[1], -0.00001)
        point = ray_origin + t * ray
        hit = trace(mesh, ray_origin, wp.normalize(ray), 240000.0)
        rgb = cartographic_surface(atlas, uv, convection, layer, point)
        if hit.face >= 0:
            rgb = wp.lerp(wp.vec3(0.29, 0.31, 0.34), wp.vec3(0.83, 0.85, 0.86),
                          surface(hit, atlas, point, classes)[0])
        output[index, 0] = wp.uint8(rgb[0] * 255.0)
        output[index, 1] = wp.uint8(rgb[1] * 255.0)
        output[index, 2] = wp.uint8(rgb[2] * 255.0)
        guides[index] = wp.uint32(0)
        return
    rng = wp.rand_init(seed + sample_index, y * width + x)
    dx = (2.0 * (float(x) + wp.randf(rng)) - float(width)) / float(height)
    dy = 1.0 - 2.0 * (float(y) + wp.randf(rng)) / float(height)
    ray = wp.normalize(forward + half_height * (right * dx + up * dy))
    hit = trace(mesh, eye, ray, 240000.0)
    pixel = sky(atmos, ray)

    guide = int(0)
    if hit.t < 240000.0:
        point = eye + ray * hit.t
        albedo = surface(hit, atlas, point, classes)
        depth_code = int(wp.min(65535.0, wp.log2(1.0 + hit.t) * 4096.0))
        if hit.ground:
            # Ground guidance preserves sharp contrast in the source map texture.
            base = wp.clamp(wp.dot(albedo, wp.vec3(0.2126, 0.7152, 0.0722)), 0.0, 1.0)
            guide = depth_code | (int(wp.sqrt(base) * 63.0) << 16) | (1 << 28)
        else:
            normal_x = int(wp.clamp((hit.normal[0] + 1.0) * 31.5, 0.0, 63.0))
            normal_z = int(wp.clamp((hit.normal[2] + 1.0) * 31.5, 0.0, 63.0))
            guide = depth_code | (normal_x << 16) | (normal_z << 22) | (2 << 28)
        light_x = tangent(atmos.sun)
        light_y = wp.cross(atmos.sun, light_x)
        jitter = wp.sample_unit_disk(rng)
        sun = wp.normalize(atmos.sun + 0.00465 * (light_x * jitter[0] + light_y * jitter[1]))
        direct = direct_light(mesh, atmos, point, hit.normal, sun)
        pixel = wp.cw_mul(albedo, direct + wp.vec3(0.016, 0.018, 0.022))
        if bounces == 0:
            pixel += wp.cw_mul(albedo, sky(atmos, hit.normal) * 0.65)
        throughput = albedo
        normal = hit.normal
        for depth in range(bounces):
            direction = cosine_direction(normal, wp.randf(rng), wp.randf(rng))
            start = point + 0.17 * normal
            bounce = trace(mesh, start, direction, 5000.0)
            if bounce.t >= 5000.0:
                pixel += wp.cw_mul(throughput, sky(atmos, direction))
                break
            point = start + bounce.t * direction
            normal = bounce.normal
            throughput = wp.cw_mul(throughput, surface(bounce, atlas, point, classes))
            bounced_sun = direct_light(mesh, atmos, point, normal, sun)
            pixel += wp.cw_mul(throughput, bounced_sun)
            if depth == bounces - 1:
                pixel += wp.cw_mul(throughput, sky(atmos, normal) * 0.24)
    pixel = visible_clouds(atmos, eye, ray, hit.t, pixel)
    if samples > 0:
        pixel = wp.lerp(accumulation[index], pixel, 1.0 / float(samples + 1))
    accumulation[index] = pixel
    output[index, 0] = display_byte(pixel[0])
    output[index, 1] = display_byte(pixel[1])
    output[index, 2] = display_byte(pixel[2])
    guides[index] = wp.uint32(guide)


@wp.func
def guide_weight(a: int, b: int):
    surface_kind = a >> 28
    if surface_kind != b >> 28:
        return 0.0
    depth_delta = float(wp.abs((a & 65535) - (b & 65535)))
    first_delta = float(wp.abs(((a >> 16) & 63) - ((b >> 16) & 63)))
    second_delta = float(wp.abs(((a >> 22) & 63) - ((b >> 22) & 63)))
    return (wp.max(0.0, 1.0 - depth_delta / 130.0)
            * wp.max(0.0, 1.0 - (first_delta + second_delta) / 8.0))


@wp.kernel
def denoise_frame(source: wp.array3d(dtype=wp.uint8), guides: wp.array2d(dtype=wp.uint32),
                  strength: float, output: wp.array3d(dtype=wp.uint8)):
    y, x = wp.tid()
    center = wp.vec3(float(source[y, x, 0]), float(source[y, x, 1]), float(source[y, x, 2]))
    guide = int(guides[y, x])
    total = wp.vec3(0.0)
    total_weight = float(0.0)
    for dy in range(-2, 3):
        for dx in range(-2, 3):
            ny, nx = y + dy, x + dx
            if ny >= 0 and ny < guides.shape[0] and nx >= 0 and nx < guides.shape[1]:
                weight = guide_weight(guide, int(guides[ny, nx])) / (1.0 + 0.5 * float(dx * dx + dy * dy))
                color = wp.vec3(float(source[ny, nx, 0]), float(source[ny, nx, 1]),
                                float(source[ny, nx, 2]))
                weight *= 1.0 / (1.0 + wp.length(center - color) / 100.0)
                total += weight * color
                total_weight += weight
    filtered = wp.lerp(center, total / wp.max(total_weight, 0.001), strength)
    output[y, x, 0] = wp.uint8(filtered[0] + 0.5)
    output[y, x, 1] = wp.uint8(filtered[1] + 0.5)
    output[y, x, 2] = wp.uint8(filtered[2] + 0.5)
