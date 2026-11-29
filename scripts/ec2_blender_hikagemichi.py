"""Model and export schematic pedestrian objects for the Azabudai PLATEAU overlay.

Run with Blender in background mode or with Python and the Blender bpy module.
For Blender, pass the exporter arguments after a double hyphen. All dimensions
are editorial defaults in metres. They are independent of the source points.
"""

import argparse
import json
from collections import Counter
from math import atan2, cos, hypot, pi, sin
from pathlib import Path
import sys

import bpy


COLORS = {
    "concrete": (.51, .54, .57, 1),
    "steel": (.23, .28, .32, 1),
    "glass": (.22, .42, .52, 1),
    "tactile": (.95, .62, .035, 1),
    "marked": (.92, .91, .83, 1),
    "sign": (.12, .36, .50, 1),
    "housing": (.075, .09, .1, 1),
    "signal": (.34, .40, .41, 1),
}
CUBE_FACES = ((0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
              (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7))


class Model:
    def __init__(self, kind, materials):
        self.collection = bpy.data.collections.new(kind)
        bpy.context.scene.collection.children.link(self.collection)
        self.materials = materials

    def mesh(self, name, vertices, faces, material):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(vertices, (), faces)
        mesh.materials.append(self.materials[material])
        mesh.update()
        obj = bpy.data.objects.new(name, mesh)
        self.collection.objects.link(obj)
        return obj

    def box(self, name, center, size, material, pitch=0):
        vertices = []
        for z_sign in (-1, 1):
            for x_sign, y_sign in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
                x = x_sign * size[0] / 2
                y = y_sign * size[1] / 2
                z = z_sign * size[2] / 2
                vertices.append((center[0] + x, center[1] + y * cos(pitch) - z * sin(pitch),
                                 center[2] + y * sin(pitch) + z * cos(pitch)))
        self.mesh(name, vertices, CUBE_FACES, material)

    def cylinder(self, name, center, radius, height, material, sides=8, horizontal=False):
        vertices = []
        for z in (-height / 2, height / 2):
            for side in range(sides):
                angle = side * 2 * pi / sides
                x, y = radius * cos(angle), radius * sin(angle)
                delta = (x, -z, y) if horizontal else (x, y, z)
                vertices.append(tuple(a + b for a, b in zip(center, delta)))
        faces = [tuple(reversed(range(sides))), tuple(range(sides, 2 * sides))]
        faces.extend((a, (a + 1) % sides, (a + 1) % sides + sides, a + sides) for a in range(sides))
        self.mesh(name, vertices, faces, material)

    def triangles(self):
        vertices, indices = [], []
        for obj in self.collection.objects:
            mesh = obj.data
            offset = len(vertices) // 3
            mesh.calc_loop_triangles()
            vertices.extend(round(float(value), 4) or 0.0 for v in mesh.vertices for value in v.co)
            indices.extend(offset + index for tri in mesh.loop_triangles for index in tri.vertices)
        return {"vertices": vertices, "indices": indices}


def crossing(model):
    # Outline a nominal zone without depicting painted roadway markings.
    for x_sign in (-1, 1):
        for y_sign in (-1, 1):
            model.box("Crossing zone side", (x_sign * 1.13, y_sign * .94, .02), (.11, .49, .018), "steel")
            model.box("Crossing zone end", (x_sign * .92, y_sign * 1.13, .02), (.35, .11, .018), "steel")


def crossing_marked(model):
    for stripe in range(5):
        model.box("Crossing stripe", (0, (stripe - 2) * .68, .022), (3.5, .38, .016), "marked")


def stairway(model, count, width, tread, rise, y_center=0):
    start = y_center - count * tread / 2
    end = start + count * tread
    # Triangulate each tread interval on the side cap. Sharing each riser
    # vertex between intervals avoids T-junctions and degenerate Blender fans.
    profile = {}
    cap = []
    for step in range(count):
        left, right = start + step * tread, start + (step + 1) * tread
        height = (step + 1) * rise
        coordinates = ((left, 0), (right, 0), (right, height), (left, height), (left, step * rise))
        a, b, c, d, e = (profile.setdefault(coordinate, len(profile)) for coordinate in coordinates)
        cap.extend(((a, b, c), (a, c, d)) if step == 0 else ((a, b, e), (b, c, e), (c, d, e)))
    boundary = Counter((a, b) for face in cap for a, b in zip(face, face[1:] + face[:1]))
    count_points = len(profile)
    vertices = [(x, y, z) for x in (-width / 2, width / 2) for y, z in profile]
    faces = [tuple(reversed(face)) for face in cap]
    faces.extend(tuple(a + count_points for a in face) for face in cap)
    faces.extend((a, b, b + count_points, a + count_points) for a, b in boundary if (b, a) not in boundary)
    model.mesh("Stair treads and risers", vertices, faces, "concrete")
    for x in (-width / 2 + .08, width / 2 - .08):
        low, high = rise + .86, count * rise + .86
        run = (count - 1) * tread
        for y, height in ((start + tread / 2, low), (end - tread / 2, high)):
            model.box("Handrail post", (x, y, height - .43), (.045, .045, .86), "steel")
        model.box("Handrail", (x, y_center, (low + high) / 2),
                  (.055, hypot(run, high - low) + .10, .055), "steel", atan2(high - low, run))


def steps(model):
    stairway(model, count=5, width=1.55, tread=.29, rise=.15)


def station_exit(model):
    stairway(model, count=4, width=2.10, tread=.33, rise=.14, y_center=-.24)
    for x in (-1.16, 1.16):
        model.box("Station portal column", (x, .77, 1.23), (.14, .18, 2.46), "steel")
    model.box("Station portal header", (0, .77, 2.39), (2.46, .21, .22), "steel")
    model.box("Station sign", (0, .64, 2.4), (1.12, .045, .16), "sign")


def vertical(model):
    stairway(model, count=7, width=1.4, tread=.24, rise=.17)
    model.box("Upper landing", (0, 1.12, .595), (1.4, .56, 1.19), "concrete")
    for x in (-.63, .63):
        model.box("Landing guard post", (x, 1.37, 1.62), (.045, .045, .86), "steel")
        model.box("Landing guard rail", (x, 1.07, 2.05), (.055, .60, .055), "steel")


def elevator(model):
    model.box("Elevator enclosure", (0, .08, 1.26), (1.48, 1.34, 2.52), "concrete")
    model.box("Elevator door frame", (0, -.606, 1.12), (1.15, .05, 2.20), "housing")
    for x in (-.242, .242):
        model.box("Elevator door leaf", (x, -.642, 1.104), (.468, .035, 2.15), "steel")
    model.box("Elevator call panel", (.631, -.596, 1.12), (.094, .026, .23), "sign")
    model.box("Elevator floor indicator", (0, -.613, 2.365), (.26, .035, .085), "sign")


def entrance(model):
    for x in (-.63, .63):
        model.box("Doorway jamb", (x, 0, 1.10), (.095, .22, 2.20), "steel")
    model.box("Doorway header", (0, 0, 2.22), (1.36, .22, .10), "steel")
    model.box("Doorway saddle", (0, 0, .018), (1.20, .25, .036), "concrete")
    for x in (-.286, .286):
        model.box("Glazed door", (x, .04, 1.08), (.548, .045, 2.102), "glass")
    for x in (-.10, .10):
        model.box("Door pull", (x, -.047, 1.09), (.028, .11, .35), "steel")


def traffic_signal(model):
    model.cylinder("Traffic signal base", (0, 0, .0625), .15, .125, "concrete")
    model.cylinder("Traffic signal pole", (0, 0, 1.48), .064, 2.75, "steel")
    model.box("Traffic signal bracket", (0, -.15, 2.46), (.12, .27, .09), "steel")
    model.box("Traffic signal housing", (0, -.31, 2.48), (.26, .15, .63), "housing")
    for elevation in (2.29, 2.48, 2.67):
        model.cylinder("Inactive signal lens", (0, -.394, elevation), .074, .026, "signal", horizontal=True)
        model.box("Signal visor", (0, -.442, elevation + .061), (.17, .13, .032), "housing", -.13)


def toilet(model):
    model.box("Facilities wayfinding plinth", (0, 0, .045), (.62, .32, .09), "concrete")
    model.box("Facilities wayfinding stand", (0, 0, .62), (.14, .12, 1.10), "steel")
    model.box("Facilities wayfinding panel", (0, 0, 1.37), (.52, .16, .61), "sign")
    for x in (-.115, .115):
        model.cylinder("Facilities pictogram head", (x, -.09, 1.52), .051, .025, "marked", horizontal=True)
        model.box("Facilities pictogram body", (x, -.09, 1.395), (.096, .025, .144), "marked")
        for offset in (-.027, .027):
            model.box("Facilities pictogram leg", (x + offset, -.09, 1.289), (.027, .025, .10), "marked")


def tactile_guide(model):
    model.box("Guide tile", (0, 0, .011), (.30, 1, .014), "tactile")
    for x in (-.096, -.032, .032, .096):
        model.box("Longitudinal raised rib", (x, 0, .022), (.023, 1, .008), "tactile")


def tactile_warning(model):
    model.box("Warning tile", (0, 0, .011), (.56, .56, .014), "tactile")
    for col in range(-2, 3):
        for row in range(-2, 3):
            model.cylinder("Raised warning dot", (col * .11, row * .11, .022), .022, .008, "tactile")


BUILDERS = (crossing, crossing_marked, station_exit, vertical, elevator, toilet, steps, traffic_signal, entrance,
            tactile_guide, tactile_warning)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--blend", type=Path, help="Optional editable Blender scene showing the model collection")
    arguments = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    args = parser.parse_args(arguments)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.unit_settings.system = "METRIC"
    bpy.context.scene.unit_settings.length_unit = "METERS"
    materials = {}
    for name, color in COLORS.items():
        material = bpy.data.materials.new(name)
        material.diffuse_color = color
        materials[name] = material
    models = []
    for build in BUILDERS:
        model = Model(build.__name__, materials)
        build(model)
        models.append(model)
    document = {"schema": 1, "units": "m", "axes": "east,north,up",
                "templates": {model.collection.name: model.triangles() for model in models}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, separators=(",", ":")) + "\n", encoding="utf-8")
    if args.blend:
        args.blend.parent.mkdir(parents=True, exist_ok=True)
        for index, model in enumerate(models):
            for obj in model.collection.objects:
                obj.location.x += (index % 3) * 5
                obj.location.y -= (index // 3) * 5
        bpy.ops.wm.save_as_mainfile(filepath=str(args.blend.resolve()), compress=True)


if __name__ == "__main__":
    main()
