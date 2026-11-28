"""Bake static building and ground diffuse-light textures from a Tokyo weather slot."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import numpy as np
import warp as wp

from cloud_model import decode_clouds
from ec2_geo import unproject
from gi_kernel import (Atmosphere, Grid, Hit, cosine_direction, direct_light, sky,
                       sunlight_transmission, surface, tangent, trace)
from mesh_scene import MESH_DIR, load_geometry
from regional_store import FORCING_STEP, NORTH, WEST
from regional_weather import interpolate_jma
from solar import solar_position


@wp.kernel
def bake_texels(mesh: wp.uint64, classes: wp.array(dtype=wp.uint8),
                categories: wp.array(dtype=wp.uint8), atlas: Grid, atmosphere: Atmosphere,
                positions: wp.array(dtype=wp.vec3), normals: wp.array(dtype=wp.vec3),
                material: wp.array(dtype=wp.uint8), is_ground: wp.array(dtype=wp.uint8),
                first: int, seed: int, samples: int, bounces: int, output: wp.array(dtype=wp.vec3)):
    index = wp.tid()
    point = positions[index]
    normal = wp.normalize(normals[index])
    primary = Hit()
    primary.face = int(material[index])
    primary.normal = normal
    primary.ground = is_ground[index] != wp.uint8(0)
    albedo = surface(primary, atlas, point, categories)
    # The modeled cloud transmittance is invariant at this texel. Jittered
    # sunlight still tests building occlusion independently for each sample.
    primary_light = Atmosphere()
    primary_light.direct = atmosphere.direct * sunlight_transmission(atmosphere, point)
    primary_light.shadows = 0
    rng = wp.rand_init(seed, index + first)
    light_x = tangent(atmosphere.sun)
    light_y = wp.cross(atmosphere.sun, light_x)
    accumulated = wp.vec3(0.0)
    for sample in range(samples):
        sun_disk = wp.sample_unit_disk(rng)
        sun = wp.normalize(atmosphere.sun + 0.00465 * (light_x * sun_disk[0] + light_y * sun_disk[1]))
        accumulated += wp.cw_mul(albedo, direct_light(mesh, primary_light, point, normal, sun))
        throughput = albedo
        path_point = point
        path_normal = normal
        for depth in range(bounces):
            direction = cosine_direction(path_normal, wp.randf(rng), wp.randf(rng))
            start = path_point + 0.17 * path_normal
            hit = trace(mesh, start, direction, 5000.0)
            if hit.t >= 5000.0:
                accumulated += wp.cw_mul(throughput, sky(atmosphere, direction))
                break
            path_point = start + hit.t * direction
            path_normal = hit.normal
            throughput = wp.cw_mul(throughput, surface(hit, atlas, path_point, classes))
            accumulated += wp.cw_mul(throughput,
                                     direct_light(mesh, atmosphere, path_point, path_normal, sun))
    output[index] = accumulated / float(samples)


def _input_atlas(data, surface_name):
    positions = data[f"{surface_name}_position"]
    normals = data[f"{surface_name}_normal"]
    valid = data[f"{surface_name}_valid"].astype(bool)
    materials = data[f"{surface_name}_material"]
    if (positions.ndim != 3 or positions.shape[-1] != 3 or normals.shape != positions.shape
            or valid.shape != positions.shape[:2] or materials.shape != valid.shape
            or not np.isfinite(positions[valid]).all()
            or not np.isfinite(normals[valid]).all()
            or np.any(np.linalg.norm(normals[valid], axis=-1) < 0.1)
            or not np.isin(materials[valid], [0, 1, 2, 3]).all()):
        raise ValueError(f"Invalid {surface_name} lightmap texel atlas")
    return positions[valid], normals[valid], materials[valid], valid


def _smoothstep(low, high, value):
    t = min(max((value - low) / (high - low), 0.), 1.)
    return t * t * (3 - 2 * t)


def _cloud_fraction(source, stamp, east, south):
    with np.load(source, allow_pickle=False) as archived:
        cloud = interpolate_jma((archived["stamps"], archived["data"]), stamp)[..., 0]
    x, z = (east - WEST) / FORCING_STEP, (south - NORTH) / FORCING_STEP
    if not (0 <= x <= cloud.shape[1] - 1 and 0 <= z <= cloud.shape[0] - 1):
        raise ValueError("Lightmap tile is outside the JMA cloud grid")
    row, col = min(int(z), cloud.shape[0] - 2), min(int(x), cloud.shape[1] - 2)
    weights_x, weights_z = np.array([1 - x + col, x - col]), np.array([1 - z + row, z - row])
    return float(np.clip(weights_z @ cloud[row:row + 2, col:col + 2] @ weights_x, 0., 1.))


def _lighting(when, center, cloud_file, weather):
    lon, lat = unproject(*center)
    sun = solar_position(when.astimezone(timezone.utc), lat, lon)
    direct = _smoothstep(0., .17, sun[1])
    sky_intensity = _smoothstep(-.13, .12, sun[1])
    metadata = {"source": "clear-sky", "sun_east_up_south": list(sun)}
    pixels, header, shifts = None, None, np.zeros((3, 2))
    if cloud_file:
        pixels, header = decode_clouds(Path(cloud_file).read_bytes())
        age = (when - datetime.fromisoformat(header["observed"])).total_seconds()
        if not 0 <= age <= 4200:
            raise ValueError("Satellite cloud observation must be within 70 minutes before the bake slot")
        shifts = np.asarray(header["wind"]) * min(age, 1200.)
        metadata.update(source="himawari", observed=header["observed"],
                        cloud_depth_max_m=header["cloud_depth_max_m"],
                        cloud_depth_source=header.get("cloud_depth_source", "stored"))
    elif weather:
        cloud = _cloud_fraction(weather, when.timestamp(), *center)
        direct *= np.exp(-1.6 * cloud / (.45 + .55 * max(sun[1], 0.)))
        metadata.update(source="jma-msm-cloud-cover", cloud_fraction=cloud)
    return (sun, direct, sky_intensity, pixels, header, shifts), metadata


def _grid(device, pixels=None, bounds=None):
    grid = Grid()
    grid.pixels = wp.array(np.empty(0, dtype="u1") if pixels is None else pixels.ravel(),
                           dtype=wp.uint8, device=device)
    if pixels is not None:
        grid.height, grid.width = pixels.shape[:2]
        grid.west, grid.north, grid.step = bounds
    return grid


def _scene(device, geometry, lighting, ground_atlas):
    with wp.ScopedDevice(device):
        mesh = None
        vertices, indices, classes = geometry
        if len(indices):
            mesh = wp.Mesh(points=wp.array(vertices, dtype=wp.vec3, device=device),
                           indices=wp.array(indices, dtype=wp.int32, device=device),
                           bvh_constructor="sah")
        class_array = wp.array(classes, dtype=wp.uint8, device=device)
        categories = wp.array(np.arange(4, dtype="u1"), dtype=wp.uint8, device=device)
        sun, direct, sky_intensity, cloud_pixels, header, shifts = lighting
        atmos = Atmosphere()
        atmos.sun = wp.vec3(*sun)
        atmos.direct = float(direct)
        atmos.daylight = float(sky_intensity)
        atmos.shadows = 1
        atmos.low_drift, atmos.mid_drift, atmos.high_drift = [wp.vec2(*shift) for shift in shifts]
        if header:
            span = header["span"]
            atmos.cloud_depth_max_m = header["cloud_depth_max_m"]
            atmos.clouds = _grid(device, cloud_pixels, (-span / 2, -span / 2, span / header["size"]))
        else:
            atmos.clouds = _grid(device)
        ground = _grid(device, *ground_atlas)
        wp.synchronize_device(device)
        return mesh, class_array, categories, ground, atmos


def _dispatch(device, interval, scene, texels, samples, bounces, seed):
    first, last = interval
    mesh, class_array, categories, ground, atmos = scene
    with wp.ScopedDevice(device):
        types = (wp.vec3, wp.vec3, wp.uint8, wp.uint8)
        points = [wp.array(a[first:last], dtype=dtype, device=device) for a, dtype in zip(texels, types, strict=True)]
        radiance = wp.empty(last - first, dtype=wp.vec3, device=device)
        wp.launch(bake_texels, dim=last - first, inputs=[mesh.id if mesh else wp.uint64(0),
                  class_array, categories, ground, atmos,
                  *points, first, seed, samples, bounces, radiance], device=device, record_tape=False)
        return radiance.numpy()


def bake_lightmaps(data, geometry, lighting, *, devices, samples=64, bounces=20, seed=607,
                   ground_atlas=(None, None)):
    """Return building and ground arrays of linear HDR diffuse radiance."""
    if not (1 <= samples <= 4096 and 0 <= bounces <= 20) or not devices:
        raise ValueError("Require at least one device, 1–4096 samples and 0–20 bounces")
    # Bake valid texels only. Surface order and the global RNG index are device-independent.
    atlases = [_input_atlas(data, label) for label in ("building", "ground")]
    texels = [np.ascontiguousarray(np.concatenate(a), dtype)
              for a, dtype in zip(zip(*(atlas[:3] for atlas in atlases), strict=True),
                                  ("<f4", "<f4", "u1"), strict=True)]
    used = [atlas[3].sum() for atlas in atlases]
    texels.append(np.repeat([0, 1], used).astype("u1"))
    n = len(texels[0])
    if n == 0:
        raise ValueError("The lightmap atlases have no valid texels")
    devices = devices[:n]
    scenes = {device: _scene(device, geometry, lighting, ground_atlas) for device in dict.fromkeys(devices)}
    if len(devices) == 1:
        device = devices[0]
        result = _dispatch(device, (0, n), scenes[device], texels, samples, bounces, seed)
    else:
        # Share the read-only CPU BVH and compile each device kernel before dispatch.
        for device in scenes:
            wp.load_module(device=device, module=__name__)
        # Building chart order clusters long paths. Smaller CPU tasks keep
        # completed workers available for the remaining parts of the atlas.
        assignments = (devices * 4)[:n] if tuple(scenes) == ("cpu",) else devices
        count = len(assignments)
        with ThreadPoolExecutor(max_workers=len(devices)) as pool:
            jobs = [pool.submit(_dispatch, device, (n * i // count, n * (i + 1) // count),
                                scenes[device], texels, samples, bounces, seed)
                    for i, device in enumerate(assignments)]
            result = np.concatenate([job.result() for job in jobs])
    if not np.isfinite(result).all() or np.any(result < 0.):
        raise RuntimeError("Nonfinite or negative radiance in the baked textures")
    outputs = {}
    offset = 0
    for label, atlas, count in zip(("building", "ground"), atlases, used, strict=True):
        mask = atlas[3]
        pixels = np.zeros((*mask.shape, 3), dtype="<f2")
        pixels[mask] = result[offset:offset + count]
        offset += count
        outputs[label] = pixels
    return outputs


def _nearby(bounds, context_m):
    tiles = json.loads((MESH_DIR / "manifest.json").read_text())["tiles"]
    west, north, east, south = bounds
    return [tile for tile in tiles if tile["bounds"][2] > west - context_m
            and tile["bounds"][0] < east + context_m and tile["bounds"][3] > north - context_m
            and tile["bounds"][1] < south + context_m]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--atlas", type=Path, required=True)
    parser.add_argument("--time", type=datetime.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", action="append")
    parser.add_argument("--cpu-workers", type=int, default=1)
    parser.add_argument("--samples", type=int, default=64)
    parser.add_argument("--bounces", type=int, default=20)
    parser.add_argument("--context-m", type=float, default=4500.)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--cloud", type=Path)
    source.add_argument("--weather", type=Path)
    source.add_argument("--clear-sky", action="store_true")
    args = parser.parse_args()
    if args.time.utcoffset() is None or not np.isfinite(args.context_m) or args.context_m < 0:
        parser.error("Require a timezone and a nonnegative context distance")
    wp.init()
    devices = args.device or (["cuda:0"] if wp.is_cuda_available() else ["cpu"])
    if len(set(devices)) != len(devices):
        parser.error("Select each device only once")
    if not 1 <= args.cpu_workers <= len(os.sched_getaffinity(0)):
        parser.error("CPU workers must fit the process CPU affinity")
    if args.cpu_workers > 1:
        if devices != ["cpu"]:
            parser.error("CPU workers require --device cpu")
        devices *= args.cpu_workers
    started = time.monotonic()
    with np.load(args.atlas, allow_pickle=False) as data:
        bounds = np.asarray(data["ground_bounds"], dtype=float)
        if (bounds.shape != (4,) or not np.isfinite(bounds).all()
                or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]):
            raise ValueError("Invalid west/north/east/south atlas bounds")
        center = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
        tiles = _nearby(bounds, args.context_m)
        if not tiles:
            raise ValueError("No PLATEAU geometry intersects the lightmap scene")
        geometry = load_geometry(tiles)
        lighting, weather_meta = _lighting(args.time, center, args.cloud, args.weather)
        begin = time.monotonic()
        maps = bake_lightmaps(data, geometry, lighting, devices=devices, samples=args.samples, bounces=args.bounces)
        metadata = {"slot": args.time.astimezone(timezone.utc).isoformat(),
                    "bounds": bounds.tolist(), "samples_per_texel": args.samples,
                    "maximum_diffuse_bounces": args.bounces, "context_m": args.context_m,
                    "weather": weather_meta, "mesh_tiles": len(tiles),
                    "device_workers": {device: devices.count(device) for device in dict.fromkeys(devices)},
                    "color": "linear HDR diffuse RGB float16", "prepare_and_bake_seconds": time.monotonic() - started,
                    "bake_seconds": time.monotonic() - begin}
        for key in ("tile", "atlas"):
            if key in data:
                metadata[key] = str(data[key].item())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=args.output.parent, prefix=args.output.stem, suffix=".part",
                                delete=False) as output:
            temporary = Path(output.name)
            try:
                np.savez_compressed(output, **maps, building_valid=data["building_valid"],
                                    ground_valid=data["ground_valid"], metadata=json.dumps(metadata))
                output.flush()
                temporary.replace(args.output)
            finally:
                temporary.unlink(missing_ok=True)
    print(json.dumps(metadata), flush=True)


if __name__ == "__main__":
    main()
