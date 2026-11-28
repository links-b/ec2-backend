"""Mass-consistent near-ground wind on the JMA MSM terrain-following grid."""

from dataclasses import dataclass

import numpy as np

from regional_store import FORCING_STEP


@dataclass(frozen=True)
class RegionalWind:
    vertical_m_s: np.ndarray
    initial_divergence_rms: float
    final_divergence_rms: float
    iterations: int


def _faces(field, axis):
    centers = np.moveaxis(field, axis, 0)
    faces = np.empty((centers.shape[0] + 1, *centers.shape[1:]), dtype=centers.dtype)
    faces[0], faces[-1] = centers[0], centers[-1]
    faces[1:-1] = .5 * (centers[:-1] + centers[1:])
    return np.moveaxis(faces, 0, axis)


def _pressure_gradient(pressure, axis, spacing):
    centers = np.moveaxis(pressure, axis, 0)
    gradient = np.empty((centers.shape[0] + 1, *centers.shape[1:]), dtype=centers.dtype)
    gradient[1:-1] = (centers[1:] - centers[:-1]) / spacing
    gradient[0] = 0 if axis == 0 else 2 * centers[0] / spacing
    gradient[-1] = -2 * centers[-1] / spacing
    return np.moveaxis(gradient, 0, axis)


def _divergence(faces, spacing):
    return sum(np.diff(face, axis=axis) / spacing[axis] for axis, face in enumerate(faces))


def _project(faces, spacing):
    # A zero pressure perturbation on each open boundary permits compensating flux.
    shape = (faces[0].shape[0] - 1, *faces[0].shape[1:])
    diagonal = np.zeros(shape)
    for axis, distance in enumerate(spacing):
        part = np.moveaxis(diagonal, axis, 0)
        part += 2 / distance**2
        part[0] += (-1 if axis == 0 else 1) / distance**2
        part[-1] += 1 / distance**2

    initial = _divergence(faces, spacing)
    residual = -initial
    pressure = np.zeros(shape)
    direction = residual / diagonal
    energy = float(np.sum(direction * residual))
    limit = energy * 1e-12
    for iterations in range(200):
        if energy <= limit:
            break
        gradient = [_pressure_gradient(direction, axis, distance) for axis, distance in enumerate(spacing)]
        delta = -_divergence(gradient, spacing)
        curvature = float(np.sum(direction * delta))
        if curvature <= 0 or not np.isfinite(curvature):
            raise RuntimeError("Regional wind pressure projection lost positive curvature")
        scale = energy / curvature
        pressure += scale * direction
        residual -= scale * delta
        update = residual / diagonal
        after = float(np.sum(update * residual))
        direction *= after / energy
        direction += update
        energy = after
    else:
        raise RuntimeError("Regional wind pressure projection did not converge")
    projected = [face - _pressure_gradient(pressure, axis, distance)
                 for axis, (face, distance) in enumerate(zip(faces, spacing, strict=True))]
    final = _divergence(projected, spacing)
    before_rms = float(np.sqrt(np.mean(initial**2)))
    after_rms = float(np.sqrt(np.mean(final**2)))
    if not np.isfinite(after_rms) or after_rms > max(1e-10, before_rms * 1e-5):
        raise RuntimeError("Regional wind projection did not satisfy mass continuity")
    return projected, before_rms, after_rms, iterations


def project_regional(field, *, spacing_m=FORCING_STEP):
    """Project a raw (cloud, east, south, up, elevation) JMA field and sample w at 10 m AGL."""
    sample = np.asarray(field, dtype=np.float64)
    if (sample.ndim != 3 or sample.shape[-1] != 5 or min(sample.shape[:2]) < 3
            or not np.isfinite(sample[..., 1:]).all() or not np.isfinite(spacing_m) or spacing_m <= 0):
        raise ValueError("Invalid JMA wind or terrain grid")
    east, south, vertical, terrain = np.moveaxis(sample[..., 1:], -1, 0)
    tilt_south, tilt_east = np.gradient(terrain, spacing_m)
    dz, layer_count, target_m = 25., 24, 10.
    center_height = (np.arange(layer_count) + .5) * dz
    edge_height = np.arange(layer_count + 1) * dz
    shear = np.minimum((center_height / target_m)**.16, 1.6)[:, None, None]
    # Contravariant flux q = w - u∂x terrain - v∂y terrain.
    # JMA provides a near-ground extrapolation. Extend it smoothly over the shallow slab.
    relative_vertical = np.minimum(edge_height / target_m, 6.)[:, None, None] * vertical
    faces = (relative_vertical, _faces(shear * south, 1), _faces(shear * east, 2))
    projected, initial, final, iterations = _project(faces, (dz, spacing_m, spacing_m))
    q, v, u = projected
    # The sample lies between ground and the first vertical face. Replace the
    # first cell's prior shear by the wind at the requested reference height.
    east_at_10m = .5 * (u[0, :, :-1] + u[0, :, 1:]) + (1. - shear[0]) * east
    south_at_10m = .5 * (v[0, :-1, :] + v[0, 1:, :]) + (1. - shear[0]) * south
    absolute_w = (target_m / dz) * q[1] + east_at_10m * tilt_east + south_at_10m * tilt_south
    return RegionalWind(absolute_w.astype(np.float32), initial, final, iterations)
