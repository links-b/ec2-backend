import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from ec2_add_hikagemichi_mesh import LAYER, add_shapes, index_placements, prepare, read_glb
from ec2_geo import LOCAL_CRS, project
from ec2_hikagemichi_placements import guide_segments, tactile_guide, tactile_warning
from ec2_map_data import MapData
from ec2_prepare_map_data import glb


TILE = "53393599"
BOUNDS = [139.740, 35.660, 139.742, 35.662]
POINTS = np.array([[0, 0, 0], [2, 0, 0], [0, 1, 2]], dtype="<f4")
INDICES = np.array([0, 1, 2], dtype="<u4")
PLACEMENT = {"id": "crossing:1", "kind": "crossing", "lat": 35.661, "lon": 139.741,
             "source": "OSM", "confidence": "low", "marking": "yes", "heading_deg": 90}
STREETS = {"schema": 1, "source_revision": "1" * 40, "source_url": "https://example.invalid",
           "placements": [PLACEMENT]}
RAW = glb(POINTS, INDICES.reshape(1, 3), np.array([0], dtype="u1"))


class HikagemichiMeshTest(unittest.TestCase):
    def test_full_and_overview_include_buildings_and_georeferenced_scene_nodes(self):
        with TemporaryDirectory() as scratch:
            base = Path(scratch) / "base"
            (base / "plateau").mkdir(parents=True)
            (base / "osm").mkdir()
            for name in ("kanto.mbtiles", "tiles.json"):
                (base / "osm" / name).write_bytes(b"fixture")
            with sqlite3.connect(base / "plateau/buildings.sqlite3") as db:
                db.execute("CREATE TABLE meshes (tile, lod, body, etag)")
                row = gzip.compress(RAW, mtime=0)
                db.executemany("INSERT INTO meshes VALUES (?,?,?,?)", [
                    (TILE, lod, row, sha256(row).hexdigest()) for lod in ("full", "overview")
                ])
            tile_origin = project(BOUNDS[0], BOUNDS[3])
            catalog = {"axis_order": ["east", "up", "south"], "world_crs": LOCAL_CRS, "tiles": [{
                "id": TILE, "bounds": BOUNDS, "origin_world_m": tile_origin, "buildings": 1,
                "lods": {lod: {"vertices": 3, "triangles": 1} for lod in ("full", "overview")},
            }]}
            (base / "plateau/catalog.json").write_text(json.dumps(catalog))
            placements = Path(scratch) / "placements.json"
            placements.write_text(json.dumps(STREETS))
            templates = Path(scratch) / "templates.json"
            model = {"vertices": POINTS.flatten().tolist(), "indices": INDICES.tolist()}
            templates.write_text(json.dumps({"schema": 1, "units": "m", "axes": "east,north,up",
                                             "templates": {"crossing": model, "crossing_marked": model}}))
            output = Path(scratch) / "output"
            revision = prepare(base, output, placements, templates)
            self.assertEqual(revision, sha256((output / "manifest.json").read_bytes()).hexdigest())
            self.assertNotIn("street_object_layer", json.loads((base / "plateau/catalog.json").read_text()))
            service = MapData(output)
            result = service.handle("/v1/plateau/tiles", "bbox=139.7409,35.6609,139.7411,35.6611", {}, lambda _: None)
            item, = json.loads(result[1])["tiles"]
            self.assertEqual((item["buildings"], item["street_objects"]), (1, 1))
            for lod in ("full", "overview"):
                query = f"tile={TILE}&lod={lod}"
                status, body, media, pairs = service.handle("/v1/plateau/mesh", query, {}, lambda _: None)
                headers = dict(pairs)
                decoded, binary = read_glb(gzip.decompress(body))
                previous, old_bin = read_glb(RAW)
                model_node = decoded["nodes"][2]
                self.assertEqual((status, media), (200, "model/gltf-binary"))
                self.assertEqual(headers["ETag"], f'"{item["lods"][lod]["etag"]}"')
                self.assertEqual(service.handle("/v1/plateau/mesh", query,
                                                {"If-None-Match": headers["ETag"]}, lambda _: None)[0], 304)
                self.assertEqual(decoded["nodes"][0], previous["nodes"][0])
                self.assertEqual(binary[:len(old_bin)], old_bin)
                self.assertEqual(decoded["nodes"][1]["name"], LAYER)
                self.assertEqual(model_node["extras"]["kind"], "crossing")
                self.assertEqual(decoded["meshes"][model_node["mesh"]]["name"], f"{LAYER}/crossing_marked")
                self.assertAlmostEqual(model_node["rotation"][1], -2**-.5)
                x, z = project(PLACEMENT["lon"], PLACEMENT["lat"])
                for actual, expected in zip(model_node["translation"], (x - tile_origin[0], 0, z - tile_origin[1])):
                    self.assertAlmostEqual(actual, expected, delta=.0001)

    def test_duplicate_positions_reuse_one_mesh_and_only_oriented_markings_draw_stripes(self):
        shapes = {"crossing": (POINTS, INDICES), "crossing_marked": (POINTS, INDICES)}
        items = [{"id": "crossing:2", **{k: v for k, v in PLACEMENT.items() if k not in ("id", "heading_deg")}},
                 {**PLACEMENT, "id": "crossing:3", "marking": "no"}]
        tile = {"id": TILE, "bounds": BOUNDS, "origin_world_m": project(BOUNDS[0], BOUNDS[3])}
        placed = index_placements({**STREETS, "placements": items}, [tile], shapes)
        updated, vertices, triangles = add_shapes(RAW, placed[TILE], shapes)
        doc, _ = read_glb(updated)
        self.assertEqual((vertices, triangles), (3, 1))
        self.assertEqual(doc["nodes"][2]["mesh"], doc["nodes"][3]["mesh"])
        self.assertEqual(doc["meshes"][1]["name"], f"{LAYER}/crossing")


    def test_tactile_blocks_follow_mapped_sidewalks_and_explicit_kerbs(self):
        sidewalk = {"highway": "footway", "footway": "sidewalk", "tactile_paving": "yes"}
        self.assertTrue(tactile_guide(sidewalk))
        for excluded in ({"footway": "crossing"}, {"bridge": "yes"}, {"tactile_indicator": "no"},
                         {"tactile_paving": "partial"}, {"tactile_paving": "no"}):
            self.assertFalse(tactile_guide({**sidewalk, **excluded}))
        self.assertFalse(tactile_warning({"highway": "crossing", "tactile_paving": "yes"}))
        self.assertTrue(tactile_warning({"kerb": "lowered", "tactile_paving": "yes"}))
        line = [(139.7408, 35.661), (139.741, 35.661), (139.741, 35.6612)]
        segments = list(guide_segments(123, line, lambda *_: True))
        self.assertEqual([round(item["heading_deg"]) for item in segments], [90, 0])
        shapes = {"tactile_guide": (POINTS, INDICES)}
        tile = {"id": TILE, "bounds": BOUNDS, "origin_world_m": project(BOUNDS[0], BOUNDS[3])}
        placed = index_placements({**STREETS, "placements": segments}, [tile], shapes)
        updated, _, _ = add_shapes(RAW, placed[TILE], shapes)
        doc, _ = read_glb(updated)
        for item, node in zip(segments, doc["nodes"][2:]):
            self.assertEqual(node["scale"], [1, 1, item["length_m"]])
        self.assertEqual(doc["nodes"][2]["mesh"], doc["nodes"][3]["mesh"])
