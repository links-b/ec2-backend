"""CPU radiance-transfer precomputation and relighting for fixed PLATEAU geometry."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

import numpy as np
from scipy.ndimage import zoom
from scipy.spatial import cKDTree
import warp as wp

from ec2_geo import unproject
from ec2_lightmap_bake import _grid, _input_atlas, _lighting, _scene
from gi_kernel import (Atmosphere, Grid, Hit, cosine_direction, direct_light, sunlight_transmission,
                       surface, tangent, trace)
from mesh_scene import load_geometry
from solar import solar_position

GROUND_EDGE = 1024
DIRECT_SAMPLES = 8
TRANSFER_SAMPLES = 64
TRANSFER_BOUNCES = 8
ANCHOR_HOURS_UTC = (2, 4, 6)
MAX_CACHE_BYTES = 200 * 1024**2
SCALE = 4095
SKY_BASE = np.array([0.56, 0.67, 0.81], dtype="f4")
SKY_NIGHT = np.array([0.018, 0.025, 0.046], dtype="f4")
SKY_SLOPE = np.array([-0.20, -0.11, 0.10], dtype="f4")
Y = np.array([0.2126, 0.7152, 0.0722], dtype="f4")



@wp.kernel
def transport(mesh:wp.uint64,classes:wp.array(dtype=wp.uint8),categories:wp.array(dtype=wp.uint8),atlas:Grid,
              positions:wp.array(dtype=wp.vec3), normals:wp.array(dtype=wp.vec3),
              material:wp.array(dtype=wp.uint8), is_ground:wp.array(dtype=wp.uint8),
              first:int, samples:int, bounces:int, sun0:wp.vec3, sun1:wp.vec3, sun2:wp.vec3,
              coeff:wp.array2d(dtype=wp.vec3)):
    index=wp.tid()
    origin=positions[index]
    normal=wp.normalize(normals[index])
    h=Hit()
    h.face=int(material[index])
    h.normal=normal
    h.ground=is_ground[index]!=wp.uint8(0)
    albedo=surface(h,atlas,origin,categories)
    unit=Atmosphere()
    unit.direct=1.0
    rng=wp.rand_init(607,index+first)
    base=wp.vec3(0.0)
    slope=wp.vec3(0.0)
    a=wp.vec3(0.0)
    b=wp.vec3(0.0)
    c=wp.vec3(0.0)
    for sample in range(samples):
        throughput=albedo
        point=origin
        n=normal
        for depth in range(bounces):
            ray=cosine_direction(n,wp.randf(rng),wp.randf(rng))
            start=point+n*0.17
            hit=trace(mesh,start,ray,5000.0)
            if hit.t>=5000.0:
                base+=throughput
                slope+=throughput*wp.clamp(ray[1],0.0,1.0)
                break
            point=start+hit.t*ray
            n=hit.normal
            throughput=wp.cw_mul(throughput,surface(hit,atlas,point,classes))
            a+=wp.cw_mul(throughput,direct_light(mesh,unit,point,n,sun0))
            b+=wp.cw_mul(throughput,direct_light(mesh,unit,point,n,sun1))
            c+=wp.cw_mul(throughput,direct_light(mesh,unit,point,n,sun2))
    coeff[index,0]=base/float(samples)
    coeff[index,1]=slope/float(samples)
    coeff[index,2]=a/float(samples)
    coeff[index,3]=b/float(samples)
    coeff[index,4]=c/float(samples)


@wp.kernel
def direct_texels(mesh: wp.uint64, categories: wp.array(dtype=wp.uint8), grid: Grid, weather: Atmosphere,
                  points: wp.array(dtype=wp.vec3), normals: wp.array(dtype=wp.vec3),
                  materials: wp.array(dtype=wp.uint8), color: wp.array(dtype=wp.vec3),
                  transmission: wp.array(dtype=float)):
    i = wp.tid()
    point = points[i]
    normal = wp.normalize(normals[i])
    hit = Hit()
    hit.face = int(materials[i])
    hit.normal = normal
    hit.ground = False
    direct = Atmosphere()
    direct.direct = weather.direct * sunlight_transmission(weather, point)
    transmission[i] = direct.direct
    color[i] = wp.cw_mul(surface(hit, grid, point, categories),
                         direct_light(mesh, direct, point, normal, weather.sun))


@wp.kernel
def ground_direct(mesh: wp.uint64, categories: wp.array(dtype=wp.uint8), grid: Grid, weather: Atmosphere,
                  west: float, north: float, dx: float, dz: float, first: int,
                  color: wp.array(dtype=wp.vec3), transmission: wp.array(dtype=float)):
    i = wp.tid()
    index = first + i
    p = wp.vec3(west + (float(index % GROUND_EDGE) + 0.5) * dx, -0.4,
                north + (float(index // GROUND_EDGE) + 0.5) * dz)
    n = wp.vec3(0.0, 1.0, 0.0)
    hit = Hit()
    hit.ground = True
    hit.normal = n
    local = Atmosphere()
    local.direct = weather.direct * sunlight_transmission(weather, p)
    transmission[i] = local.direct
    u = tangent(weather.sun)
    v = wp.cross(weather.sun, u)
    result = wp.vec3(0.0)
    for j in range(DIRECT_SAMPLES):
        px = (float(j % 4) + 0.5) * 0.25 - 0.5
        pz = (float((j * 5) % 8) + 0.5) * 0.125 - 0.5
        angle = 6.28318530718 * float(j) * 0.61803398875
        radius = 0.00465 * wp.sqrt((float(j) + 0.5) * 0.125)
        sun = wp.normalize(weather.sun + radius * (u * wp.cos(angle) + v * wp.sin(angle)))
        result += direct_light(mesh, local, p + wp.vec3(px * dx, 0.0, pz * dz), n, sun)
    color[i] = wp.cw_mul(surface(hit, grid, p, categories), result / float(DIRECT_SAMPLES))


def anchor_day(slot):
    day = slot.astimezone(timezone.utc).date()
    # Monthly anchor geometry is shared across consecutive daytime updates.
    return date(day.year, day.month, 15)


def anchor_weights(slot):
    stamp = slot.astimezone(timezone.utc)
    hour = stamp.hour + stamp.minute / 60
    start, middle, end = ANCHOR_HOURS_UTC
    if not start <= hour <= end:
        raise ValueError("PRT slots must be between 11:00 and 15:00 JST")
    if hour <= middle:
        return 2, 3, (hour - start) / (middle - start)
    return 3, 4, (hour - middle) / (end - middle)


def anchor_directions(slot, center):
    day = anchor_day(slot)
    lon, lat = unproject(*center)
    return [wp.vec3(*solar_position(datetime.combine(day, time(hour), timezone.utc), lat, lon))
            for hour in ANCHOR_HOURS_UTC]


def mix(coeff, daylight, transmission, weights):
    left, right, alpha = weights
    sky = coeff[:, 0] * (0.53 * daylight * SKY_BASE + SKY_NIGHT)
    sky += coeff[:, 1] * (0.53 * daylight * SKY_SLOPE)
    bounce = coeff[:, left] + alpha * (coeff[:, right] - coeff[:, left])
    return sky + bounce * transmission[:, None]


def denoise_building(coeff, positions, normals, materials, workers):
    guide = coeff[:, 0] @ Y
    tree = cKDTree(np.column_stack((positions, normals * 10)))
    distances, indices = tree.query(tree.data, k=24, distance_upper_bound=10, workers=workers)
    np.minimum(indices, len(guide) - 1, out=indices)
    for _ in range(2):
        denoised = np.empty_like(coeff)
        for start in range(0, len(guide), 8000):
            bounds = slice(start, start + 8000)
            chosen = indices[bounds]
            delta = positions[chosen] - positions[bounds, None]
            off_plane = np.abs(np.einsum("nij,nj->ni", delta, normals[bounds]))
            weights = np.exp(-distances[bounds] ** 2 / 28 - 25 * (guide[chosen] - guide[bounds, None]) ** 2)
            weights *= (materials[chosen] == materials[bounds, None]) & (off_plane < 0.45)
            denoised[bounds] = np.einsum("ni,nijk->njk", weights, coeff[chosen]) / weights.sum(1)[:, None, None]
        coeff = denoised
    return coeff


def denoise_ground(coeff, edge):
    atlas = coeff.reshape(edge, edge, 5, 3)
    guide = atlas[:, :, 0] @ Y
    weights_1d = (1, 4, 6, 4, 1)
    for stride in (1, 2, 4):
        total = np.zeros((edge, edge), dtype="f4")
        denoised = np.zeros_like(atlas)
        for oy, wy in enumerate(weights_1d, -2):
            for ox, wx in enumerate(weights_1d, -2):
                dy, dx = oy * stride, ox * stride
                if dy * dy + dx * dx > (stride * 2.4)**2 or abs(dy) >= edge or abs(dx) >= edge:
                    continue
                target = (slice(max(0, dy), min(edge, edge + dy)), slice(max(0, dx), min(edge, edge + dx)))
                source = (slice(max(0, -dy), min(edge, edge - dy)), slice(max(0, -dx), min(edge, edge - dx)))
                weights = wx * wy * np.exp(-30 * (guide[target] - guide[source]) ** 2)
                total[target] += weights
                denoised[target] += atlas[source] * weights[:, :, None, None]
        atlas = denoised / total[:, :, None, None]
    return atlas.reshape(coeff.shape)


def atomic_npz(path, **arrays):
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.stem}-", delete=False) as output:
        temporary = Path(output.name)
        try:
            np.savez(output, **arrays)
            output.flush()
            os.fsync(output.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def pack_coefficients(coeff):
    if not np.isfinite(coeff).all() or coeff.min() < 0 or coeff.max() > 8:
        raise ValueError("PRT coefficient exceeds its finite fixed-point range")
    return np.rint(coeff * SCALE).astype("<i2")


class CpuPRT:
    def __init__(self, tiles, workers):
        self.workers = workers
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.mesh, self.classes, self.categories, self.grid, _ = _scene(
            "cpu", load_geometry(tiles), ((0, 1, 0), 1, 1, None, None, [(0, 0)] * 3), (None, None))
        self.mesh_id = self.mesh.id
        wp.load_module(device="cpu", module=__name__)

    def close(self):
        self.pool.shutdown()

    def chunks(self, total, render):
        count = min(total, self.workers * 4)
        return list(self.pool.map(render, ((i * total // count, (i + 1) * total // count) for i in range(count))))

    @staticmethod
    def values(arrays, first, last):
        return [wp.array(a[first:last], dtype=d, device="cpu")
                for a, d in zip(arrays, (wp.vec3, wp.vec3, wp.uint8, wp.uint8))]

    def build_transfer(self, arrays, geometry, masks, slot, center, path):
        suns = anchor_directions(slot, center)
        building, ground = masks
        builds = int(building.sum())

        def trace_chunk(bounds):
            first, last = bounds
            coeff = wp.empty((last - first, 5), dtype=wp.vec3, device="cpu")
            wp.launch(transport, dim=last - first, inputs=[
                self.mesh_id, self.classes, self.categories, self.grid, *self.values(arrays, first, last), first,
                TRANSFER_SAMPLES, TRANSFER_BOUNCES, *suns, coeff], device="cpu", record_tape=False)
            return coeff.numpy()

        coefficients = np.concatenate(self.chunks(len(arrays[0]), trace_chunk))
        building_coeff = denoise_building(coefficients[:builds], *geometry, self.workers)
        ground_coeff = denoise_ground(coefficients[builds:], ground.shape[0])
        building_packed = pack_coefficients(building_coeff)
        ground_packed = pack_coefficients(ground_coeff)
        atomic_npz(path, building=building_packed, ground=ground_packed)
        return building_packed.astype("f4") / SCALE, ground_packed.astype("f4") / SCALE

    def update(self, atlas, cache, path, slot, cloud, jma):
        with np.load(atlas / "texels.npz", allow_pickle=False) as source:
            bounds = source["ground_bounds"]
            entries = [_input_atlas(source, name) for name in ("building", "ground")]
            atlas_id, tile = str(source["atlas"].item()), str(source["tile"].item())
        west, north, east, south = bounds
        center = ((west + east) / 2, (north + south) / 2)
        masks = [entry[3] for entry in entries]
        if masks[1].shape != (256, 256) or not masks[1].all():
            raise ValueError("PRT requires a complete 256² indirect ground atlas")
        if cache.is_file() and cache.stat().st_size <= MAX_CACHE_BYTES:
            with np.load(cache, allow_pickle=False) as packed:
                coefficients = [packed[name].astype("f4") / SCALE for name in ("building", "ground")]
            if any(coeff.shape != (int(mask.sum()), 5, 3) for coeff, mask in zip(coefficients, masks)):
                raise ValueError("PRT coefficient cache shape does not match atlas")
        else:
            arrays = [np.ascontiguousarray(np.concatenate(values), dtype) for values, dtype in zip(
                zip(*(entry[:3] for entry in entries)), ("f4", "f4", "u1"))]
            tags = np.repeat([0, 1], [int(mask.sum()) for mask in masks]).astype("u1")
            arrays.append(tags)
            coefficients = self.build_transfer(arrays, entries[0][:3], masks, slot, center, cache)
        lighting, weather = _lighting(slot, center, cloud, jma)
        sun, direct, daylight, cloud_pixels, header, shifts = lighting
        atmos = Atmosphere()
        atmos.sun, atmos.direct, atmos.daylight, atmos.shadows = wp.vec3(*sun), direct, daylight, 1
        atmos.low_drift, atmos.mid_drift, atmos.high_drift = [wp.vec2(*shift) for shift in shifts]
        if header:
            span = header["span"]
            atmos.cloud_depth_max_m = header["cloud_depth_max_m"]
            atmos.clouds = _grid("cpu", cloud_pixels, (-span / 2, -span / 2, span / header["size"]))
        else:
            atmos.clouds = _grid("cpu")
        weights = anchor_weights(slot)
        building, ground = entries
        dx, dz = (east - west) / GROUND_EDGE, (south - north) / GROUND_EDGE

        def query(bounds, surface):
            first, last = bounds
            rgb = wp.empty(last - first, dtype=wp.vec3, device="cpu")
            trans = wp.empty(last - first, dtype=float, device="cpu")
            common = [self.mesh_id, self.categories, self.grid, atmos]
            if surface == "building":
                values = self.values(building[:3], first, last)
                wp.launch(direct_texels, dim=last - first, inputs=[*common, *values, rgb, trans],
                          device="cpu", record_tape=False)
            else:
                wp.launch(ground_direct, dim=last - first, inputs=[
                    *common, west, north, dx, dz, first, rgb, trans], device="cpu", record_tape=False)
            return rgb.numpy(), trans.numpy()

        begin = monotonic()
        building_rays = self.chunks(len(building[0]), lambda interval: query(interval, "building"))
        ground_rays = self.chunks(GROUND_EDGE ** 2, lambda interval: query(interval, "ground"))
        building_direct, building_transmission = [np.concatenate(part) for part in zip(*building_rays)]
        ground_rgb, ground_transmission = [np.concatenate(part) for part in zip(*ground_rays)]
        building_rgb = mix(coefficients[0], daylight, building_transmission, weights) + building_direct
        ground_edge = ground[3].shape[0]
        factor = GROUND_EDGE / ground_edge
        # Apply cloud transmittance after interpolating the denoised sun response.
        ground_sky = mix(coefficients[1], daylight, np.zeros(ground_edge**2, "f4"), weights)
        left, right, alpha = weights
        ground_bounce = coefficients[1][:, left] + alpha * (coefficients[1][:, right] - coefficients[1][:, left])
        for layer, blend in ((ground_sky, 1), (ground_bounce, ground_transmission[:, None])):
            upsampled = zoom(layer.reshape((ground_edge, ground_edge, 3)), (factor, factor, 1),
                             order=1, mode="nearest", prefilter=False, grid_mode=True)
            ground_rgb += upsampled.reshape((-1, 3)) * blend
        result = np.zeros((*masks[0].shape, 3), dtype="<f2")
        ground_rgb = ground_rgb.reshape((GROUND_EDGE, GROUND_EDGE, 3))
        if not all(np.isfinite(rgb).all() and np.min(rgb) >= 0 for rgb in (building_rgb, ground_rgb)):
            raise ValueError("PRT produced negative or non-finite light")
        result[masks[0]] = building_rgb
        metadata = {
            "slot": slot.astimezone(timezone.utc).isoformat(), "tile": tile, "atlas": atlas_id,
            "method": "precomputed-radiance-transfer", "samples_per_texel": TRANSFER_SAMPLES,
            "maximum_diffuse_bounces": TRANSFER_BOUNCES, "context_m": 22000,
            "weather": weather, "bake_seconds": monotonic() - begin,
            "prt": {"anchor_date": anchor_day(slot).isoformat(), "anchor_hours_utc": ANCHOR_HOURS_UTC,
                    "ground_direct_samples": DIRECT_SAMPLES, "building_direct_samples": 1,
                    "ground_indirect_edge": ground_edge, "indirect_denoised": True},
            "ground_update_edge": GROUND_EDGE,
        }
        atomic_npz(path, building=result, ground=ground_rgb.astype("<f2"), building_valid=masks[0],
                   ground_valid=np.ones((GROUND_EDGE, GROUND_EDGE), dtype=bool), metadata=json.dumps(metadata))
