from pathlib import Path
import gzip
from hashlib import sha256
import json
import sqlite3
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from ec2_encode_lightmap import KTX_MAGIC, PNG_MAGIC, dilated_lighting, encode_surface, png, resized_appearance
from ec2_lighting_usdz import CACHE_FILENAME, convert
from ec2_lightmap_api import LightmapData, LightmapDataError, tile_metadata
from ec2_prepare_lightmap import glb, ground_cell


TILE = "53394611"
ATLAS = "a" * 64
TEXTURE = "b" * 64
MESH_ETAG = "c" * 64
SLOT = "20261128T040000Z"


class LightmapTest(unittest.TestCase):
    def test_legacy_texture_dimensions_from_its_surface(self):
        tile = {"surfaces": {"ground": {"width": 256, "height": 256, "textures": {
            "ktx2": {"bytes": 30_000}, "png": {"width": 128, "height": 100}
        }}}}
        textures = tile_metadata(tile)["surfaces"]["ground"]["textures"]
        self.assertEqual((textures["ktx2"]["width"], textures["ktx2"]["height"]), (256, 256))
        self.assertEqual((textures["png"]["width"], textures["png"]["height"]), (128, 100))

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "lighting-data"
        (self.root / "slots").mkdir(parents=True)
        points = np.asarray([[0, 0, 0], [0, 0, 1], [1, 0, 1]], dtype=np.float32)
        faces = np.asarray([[0, 1, 2]], dtype=np.uint32)
        uv = np.asarray([[0, 0], [0, 1], [1, 1]], dtype=np.float32)
        self.glb = glb(points, faces, uv)
        with sqlite3.connect(self.root / "geometry.sqlite3") as db:
            db.execute("CREATE TABLE meshes (tile,atlas,surface,body,etag)")
            db.execute("INSERT INTO meshes VALUES (?,?,?,?,?)", (TILE, ATLAS, "ground", gzip.compress(self.glb), MESH_ETAG))
        with sqlite3.connect(self.root / "slots" / f"{SLOT}.sqlite3") as db:
            db.execute("CREATE TABLE tiles (tile,metadata)")
            db.execute("INSERT INTO tiles VALUES (?,?)", (TILE, '{"bounds":[139.75,35.67,139.78,35.69]}'))
            db.execute("CREATE TABLE textures (tile,atlas,surface,format,body,etag)")
            db.execute("INSERT INTO textures VALUES (?,?,?,?,?,?)", (TILE, ATLAS, "ground", "ktx2", KTX_MAGIC, TEXTURE))
        self.api = LightmapData(self.root)
        self.charges = []

    def request(self, route, params="", headers=None):
        return self.api.handle("/v1/lighting/" + route, params, headers or {}, self.charges.append)

    def test_discovery_and_bounds(self):
        status, raw, _, _ = self.request("slots")
        self.assertEqual((status, json.loads(raw)), (200, {"slots_utc": [SLOT]}))
        _, tile_json, _, _ = self.request("tiles", "slot=" + SLOT)
        self.assertEqual(len(json.loads(tile_json)["tiles"]), 1)
        _, tile_json, _, _ = self.request("tiles", f"slot={SLOT}&bbox=140,35,141,36")
        self.assertEqual(json.loads(tile_json)["tiles"], [])
        self.assertEqual(self.charges, [1, 1, 1])

    def test_prt_method_is_advertised_even_for_an_empty_viewport(self):
        with sqlite3.connect(self.root / "slots" / f"{SLOT}.sqlite3") as db:
            db.execute("UPDATE tiles SET metadata=?", (json.dumps({
                "bounds": [139.75, 35.67, 139.78, 35.69],
                "method": "precomputed-radiance-transfer",
            }),))
        _, body, _, _ = self.request("tiles", f"slot={SLOT}&bbox=140,35,141,36")
        self.assertEqual(json.loads(body)["model"], "precomputed-radiance-transfer")
        self.assertEqual(json.loads(body)["tiles"], [])

    def test_viewport_enriches_every_intersecting_tile_only(self):
        def record(identifier, bounds):
            return identifier, json.dumps({"tile": identifier, "bounds": bounds})

        east = "53394612"
        outside = "53394613"
        with sqlite3.connect(self.root / "slots" / f"{SLOT}.sqlite3") as db:
            db.execute("DELETE FROM tiles")
            db.executemany("INSERT INTO tiles VALUES (?,?)", [
                record(TILE, [139.75, 35.67, 139.77, 35.69]),
                record(east, [139.77, 35.67, 139.79, 35.69]),
                record(outside, [139.79, 35.67, 139.81, 35.69]),
            ])
        with patch("ec2_lightmap_api.tile_metadata", wraps=tile_metadata) as enrich:
            status, body, _, _ = self.request("tiles", f"slot={SLOT}&bbox=139.76,35.68,139.79,35.69")
        self.assertEqual(status, 200)
        self.assertEqual([tile["tile"] for tile in json.loads(body)["tiles"]], [TILE, east])
        self.assertEqual([call.args[0]["tile"] for call in enrich.call_args_list], [TILE, east])

    def test_texture_binds_the_atlas_and_is_immutable(self):
        query = f"slot={SLOT}&tile={TILE}&surface=ground&revision={TEXTURE}"
        status, raw, kind, headers = self.request("texture", query)
        self.assertEqual((status, raw, kind), (200, KTX_MAGIC, "image/ktx2"))
        self.assertEqual(dict(headers)["X-Lighting-Atlas"], ATLAS)
        self.assertIn("immutable", dict(headers)["Cache-Control"])
        self.assertEqual(self.request("texture", query, {"If-None-Match": f'"{TEXTURE}"'})[:2], (304, b""))
        with self.assertRaises(LightmapDataError) as caught:
            self.request("texture", query.replace(TEXTURE, ATLAS))
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "lighting_texture_revision_not_found"))

    def test_usdz_preserves_baked_texture_coordinates_and_cache(self):
        from pxr import Usd, UsdGeom

        query = f"tile={TILE}&surface=ground&atlas={ATLAS}&format=usdz"
        status, raw, kind, headers = self.request("mesh", query)
        self.assertEqual((status, kind), (200, "model/vnd.usdz+zip"))
        self.assertEqual(dict(headers)["X-Lighting-Atlas"], ATLAS)
        self.assertIn("immutable", dict(headers)["Cache-Control"])
        path = self.root / "Tile.usdz"
        decoded = gzip.decompress(raw)
        path.write_bytes(decoded)
        name, extra = struct.unpack_from("<HH", decoded, 26)
        self.assertEqual((30 + name + extra) % 64, 0)
        stage = Usd.Stage.Open(str(path))
        mesh = UsdGeom.Mesh(stage.GetPrimAtPath("/Tile/Mesh"))
        uv = UsdGeom.PrimvarsAPI(mesh).GetPrimvar("st")
        self.assertEqual(uv.GetInterpolation(), "vertex")
        np.testing.assert_array_equal(np.asarray(uv.Get()), [[0, 1], [0, 0], [1, 0]])
        self.assertEqual(list(mesh.GetFaceVertexIndicesAttr().Get()), [0, 1, 2])
        tag = sha256(raw).hexdigest()
        self.assertEqual(convert(gzip.compress(self.glb)), (raw, tag))

        with sqlite3.connect(self.root.parent / CACHE_FILENAME) as db:
            db.execute("CREATE TABLE meshes (source_etag, body, etag)")
            db.execute("INSERT INTO meshes VALUES (?,?,?)", (MESH_ETAG, raw, tag))
        metadata = {"texcoord": "TEXCOORD_1", "bounds": [139.75,35.67,139.78,35.69],
                    "surfaces": {"ground": {"width": 2, "height": 2, "mesh": {
                        "path": "/v1/lighting/mesh?" + query.removesuffix("&format=usdz"), "etag": MESH_ETAG,
                    }}}}
        with sqlite3.connect(self.root / "slots" / f"{SLOT}.sqlite3") as db:
            db.execute("UPDATE tiles SET metadata=?", (json.dumps(metadata),))
        with patch("ec2_lightmap_api.convert_cached", side_effect=AssertionError("unexpected conversion")):
            self.assertEqual(self.request("mesh", query, {"If-None-Match": f'"{tag}"'})[:2], (304, b""))
        catalog = json.loads(self.request("tiles", f"slot={SLOT}")[1])
        self.assertEqual((catalog["mesh_format"], catalog["texcoord_origin"]), ("USDZ", "bottom-left"))
        self.assertEqual(catalog["tiles"][0]["surfaces"]["ground"]["mesh"], {
            "path": "/v1/lighting/mesh?" + query, "etag": tag, "bytes": len(raw),
        })

    def test_invalid_or_unavailable_slot(self):
        for value, expected in (("20261128T040100Z", 400), ("20261128T050000Z", 404), ("../../1", 400)):
            with self.subTest(value=value), self.assertRaises(LightmapDataError) as error:
                self.request("tiles", "slot=" + value)
            self.assertEqual(error.exception.status, expected)

    def test_ground_grid_is_seamless(self):
        _, first = ground_cell(TILE)
        _, east = ground_cell("53394612")
        _, north = ground_cell("53394621")
        self.assertEqual(first[2], east[0])
        self.assertEqual(first[3], north[1])

    def test_png_and_atlas_padding(self):
        linear = np.zeros((11, 11, 3), dtype=np.float32)
        linear[5, 5] = [1, .5, 0]
        valid = np.zeros((11, 11), dtype=bool)
        valid[5, 5] = True
        display = dilated_lighting(linear, valid)
        self.assertEqual(display[5, 5].tolist(), [188, 156, 0])
        self.assertEqual(display[1, 5].tolist(), [188, 156, 0])
        self.assertEqual(display[0, 5].tolist(), [0, 0, 0])
        self.assertTrue(png(display).startswith(PNG_MAGIC))

    def test_odd_atlas_box_filter_integrates_full_uv_extent(self):
        pixels = np.zeros((1, 5, 3), dtype=np.float32)
        pixels[:, 2:, :] = 1
        scaled = resized_appearance(pixels, 2, 1)
        np.testing.assert_allclose(scaled[..., 0], [[.2, 1.]])
        np.testing.assert_allclose(scaled.mean(axis=(0, 1)), pixels.mean(axis=(0, 1)))

    def test_dense_formats_downsample_independently(self):
        width, height = 55, 47
        valid = np.ones((height, width), dtype=bool)
        rng = np.random.default_rng(43)
        radiance = rng.random((height, width, 3), dtype=np.float32)
        meta = {"width": width, "height": height, "valid_texels": width * height}

        def fake_ktx(_encoder, source, _destination, _threads, encoded_w, encoded_h):
            self.assertEqual(struct.unpack_from(">II", source.read_bytes(), 16), (encoded_w, encoded_h))
            return bytes(encoded_w * encoded_h // 4)

        with patch("ec2_encode_lightmap.MAX_ASSET_BYTES", 1000), patch("ec2_encode_lightmap.ktx2", fake_ktx):
            output, rows = encode_surface(SLOT, TILE, ATLAS, "building", radiance, valid, meta, self.root, "fake", 1)
        self.assertEqual((output["width"], output["height"]), (width, height))
        textures = output["textures"]
        self.assertEqual((textures["ktx2"]["width"], textures["ktx2"]["height"]), (width, height))
        self.assertLess(textures["png"]["width"], width)
        self.assertLess(textures["png"]["height"], height)
        _, _, _, _, encoded_png, _ = rows[1]
        self.assertEqual(struct.unpack_from(">II", encoded_png, 16),
                         (textures["png"]["width"], textures["png"]["height"]))
        self.assertLessEqual(len(encoded_png), 1000)

        def oversized_ktx(_encoder, _source, _destination, _threads, encoded_w, encoded_h):
            return bytes(encoded_w * encoded_h)

        with patch("ec2_encode_lightmap.MAX_ASSET_BYTES", 1000), patch("ec2_encode_lightmap.ktx2", oversized_ktx):
            output, rows = encode_surface(SLOT, TILE, ATLAS, "building", np.zeros_like(radiance), valid, meta,
                                          self.root, "fake", 1)
            revised, revised_rows = encode_surface(SLOT, TILE, "c" * 64, "building", np.zeros_like(radiance),
                                                   valid, meta, self.root, "fake", 1)
        textures = output["textures"]
        self.assertLess(textures["ktx2"]["width"], width)
        self.assertLess(textures["ktx2"]["height"], height)
        self.assertEqual((textures["png"]["width"], textures["png"]["height"]), (width, height))
        self.assertLessEqual(len(rows[0][4]), 1000)
        for original, changed in zip(rows, revised_rows, strict=True):
            self.assertEqual(original[4], changed[4])
            self.assertNotEqual(original[5], changed[5])
        self.assertNotEqual(textures["ktx2"]["path"], revised["textures"]["ktx2"]["path"])


if __name__ == "__main__":
    unittest.main()
