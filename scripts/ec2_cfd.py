"""Nested CPU wind calculation on a 3-D finite-volume grid."""

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class WindSlice:
    vertical_mm_s: np.ndarray
    initial_divergence_rms: float
    final_divergence_rms: float
    pressure_iterations: int
    steps: int


def _slice(axis, start, stop, dimensions=3):
    index = [slice(None)] * dimensions
    index[axis] = slice(start, stop)
    return tuple(index)


class Grid:
    """Cell centers and the open faces of an east/south/up rectangular domain."""

    def __init__(self, roof_m, cell_m, layers):
        self.h = float(cell_m)
        height = (np.arange(layers, dtype=np.float32) + .5) * self.h
        self.fluid = height[:, None, None] > roof_m
        self.links = []
        self.previous_pressure = None
        # Diagonal of -div(grad), scaled by h². Exterior pressure is zero
        # at its boundary face, one half-cell from the nearest center.
        self.diagonal = np.zeros(self.fluid.shape, dtype=np.float32)
        for axis in range(3):
            left, right = _slice(axis, None, -1), _slice(axis, 1, None)
            links = self.fluid[left] & self.fluid[right]
            lower, upper = _slice(axis, 0, 1), _slice(axis, -1, None)
            self.diagonal[left] += links
            self.diagonal[right] += links
            if axis != 0:
                self.diagonal[lower] += 2 * self.fluid[lower]
            self.diagonal[upper] += 2 * self.fluid[upper]
            self.links.append((axis, left, right, lower, upper, links))
        if np.any(self.fluid & (self.diagonal == 0)):
            raise ValueError("CFD grid contains an isolated fluid cell")
        self.diagonal[~self.fluid] = 1

    def faces(self, velocity, boundary):
        faces = []
        for axis, left, right, lower, upper, links in self.links:
            shape = list(self.fluid.shape)
            shape[axis] += 1
            field = velocity[axis]
            face = np.zeros(shape, dtype=np.float32)
            face[_slice(axis, 1, -1)] = (field[left] + field[right]) * (.5 * links)
            if axis != 0:
                face[lower] = (field[lower] + boundary[axis][lower]) * (.5 * self.fluid[lower])
            face[upper] = (field[upper] + boundary[axis][upper]) * (.5 * self.fluid[upper])
            faces.append(face)
        return faces

    def divergence(self, faces):
        total = np.zeros(self.fluid.shape, dtype=np.float32)
        for axis, face in enumerate(faces):
            total += face[_slice(axis, 1, None)] - face[_slice(axis, None, -1)]
        return total / self.h

    def apply_pressure_matrix(self, pressure):
        result = self.diagonal * pressure
        for _, left, right, _, _, links in self.links:
            result[left] -= links * pressure[right]
            result[right] -= links * pressure[left]
        return result

    def pressure(self, divergence, iterations, relative_tolerance):
        residual = -self.h**2 * divergence
        pressure = np.zeros_like(residual)
        direction = residual / self.diagonal
        energy = np.sum(direction * residual, dtype=np.float64)
        target = energy * relative_tolerance**2
        if self.previous_pressure is not None and energy > 0:
            # Compare with the zero guess and keep the original tolerance target.
            warm_residual = residual - self.apply_pressure_matrix(self.previous_pressure)
            warm_direction = warm_residual / self.diagonal
            warm_energy = np.sum(warm_direction * warm_residual, dtype=np.float64)
            if warm_energy < energy:
                pressure = self.previous_pressure.copy()
                residual, direction, energy = warm_residual, warm_direction, warm_energy
        iterations_used = iterations
        for step in range(iterations):
            if energy <= target:
                iterations_used = step
                break
            delta = self.apply_pressure_matrix(direction)
            curvature = np.sum(direction * delta, dtype=np.float64)
            if curvature <= 0 or not np.isfinite(curvature):
                raise RuntimeError("CFD pressure iteration lost positive curvature")
            scale = energy / curvature
            pressure += scale * direction
            residual -= scale * delta
            correction = residual / self.diagonal
            after = np.sum(correction * residual, dtype=np.float64)
            direction *= after / energy
            direction += correction
            energy = after
        self.previous_pressure = pressure
        return pressure, iterations_used

    def project(self, faces, max_iterations, relative_tolerance):
        divergence = self.divergence(faces)
        pressure, steps = self.pressure(divergence, max_iterations, relative_tolerance)
        for axis, left, right, lower, upper, links in self.links:
            face = faces[axis]
            face[_slice(axis, 1, -1)] += (pressure[left] - pressure[right]) * (links / self.h)
            if axis != 0:
                face[lower] -= pressure[lower] * (2 * self.fluid[lower] / self.h)
            face[upper] += pressure[upper] * (2 * self.fluid[upper] / self.h)
        return divergence, steps

    def velocity(self, faces):
        return np.stack([.5 * (face[_slice(axis, None, -1)] + face[_slice(axis, 1, None)])
                         for axis, face in enumerate(faces)])

    def evolve(self, velocity, boundary, dt, viscosity):
        updated = velocity.copy()
        for axis in range(3):
            # Velocity has one additional, leading component dimension.
            left, right = _slice(axis + 1, None, -1, 4), _slice(axis + 1, 1, None, 4)
            lower, upper = _slice(axis + 1, 0, 1, 4), _slice(axis + 1, -1, None, 4)
            behind, ahead = np.empty_like(velocity), np.empty_like(velocity)
            behind[right] = velocity[left]
            ahead[left] = velocity[right]
            behind[lower] = 0 if axis == 0 else boundary[lower]
            ahead[upper] = boundary[upper]
            speed = velocity[axis]
            updated += (dt / self.h) * (np.maximum(speed, 0)[None] * (behind - velocity)
                                        + np.minimum(speed, 0)[None] * (velocity - ahead))
            updated += (viscosity * dt / self.h**2) * (behind + ahead - 2 * velocity)
        updated *= self.fluid[None]
        return updated


def solve(roof_m, east, south, *, background_vertical=0., cell_m=8., layers=24,
          height_m=10., steps=10, pressure_iterations=180, tolerance=0.0005,
          viscosity=0.8) -> WindSlice:
    """Return vertically interpolated, signed mm/s and continuity diagnostics.

    Arrays run north to south and west to east. Positive velocity is up.
    Cells covered by solid geometry at the requested height use -32768.
    """
    roof = np.asarray(roof_m, dtype=np.float32)
    if (roof.ndim != 2 or min(roof.shape) < 3 or not np.isfinite(roof).all() or
            np.min(roof) < 0 or not np.isfinite([east, south, background_vertical, cell_m,
                                               height_m, tolerance, viscosity]).all() or
            cell_m <= 0 or not 0 < height_m < cell_m * layers or layers < 3 or
            viscosity < 0 or steps < 1 or pressure_iterations < 1 or not 0 < tolerance < 1):
        raise ValueError("Invalid CFD geometry or boundary conditions")
    domain = Grid(roof, cell_m, layers)
    if not domain.fluid.any():
        raise ValueError("CFD domain has no fluid")
    h = float(cell_m)
    heights = (np.arange(layers, dtype=np.float32) + .5) * h
    shear = np.minimum((heights / 10.)**.16, 1.8)
    # The lower wall has zero flux; forecast vertical motion enters near the open top.
    profile = np.stack((background_vertical * heights / (layers * h), south * shear, east * shear))
    boundary = np.broadcast_to(profile[:, :, None, None], (3, layers, *roof.shape))
    velocity = (boundary * domain.fluid).astype(np.float32)
    total_iterations = 0
    initial = final = 0.
    for index in range(steps):
        if index:
            # CFL limit for explicit upwind advection and diffusion.
            speed = float(np.abs(velocity).sum(axis=0).max())
            dt = min(1., .65 / max(speed / h + 6 * viscosity / h**2, 1e-6))
            velocity = domain.evolve(velocity, boundary, dt, viscosity)
        faces = domain.faces(velocity, boundary)
        divergence, iterations = domain.project(faces, pressure_iterations, tolerance)
        after = domain.divergence(faces)
        if index == 0:
            initial = float(np.sqrt(np.mean(divergence[domain.fluid]**2, dtype=np.float64)))
        final = float(np.sqrt(np.mean(after[domain.fluid]**2, dtype=np.float64)))
        if not np.isfinite(final):
            raise RuntimeError("CFD solution did not remain finite")
        total_iterations += iterations
        velocity = domain.velocity(faces)
    cell = int(height_m / h)
    fraction = height_m / h - cell
    vertical = faces[0][cell] * (1 - fraction) + faces[0][cell + 1] * fraction
    values = np.clip(np.rint(vertical * 1000), -32767, 32767).astype("<i2")
    values[roof >= height_m] = -32768
    return WindSlice(values, initial, final, total_iterations, steps)
