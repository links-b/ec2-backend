import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree

import numpy as np

from ec2_add_plateau_lods import HREF, ID, coordinates, polygons
from ec2_map_data import GLB, MVT, USDZ, USDZ_FORMAT, MapData, MapDataError
from ec2_prepare_map_data import glb, plan_feature


class MapDataTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "plateau").mkdir()
        (self.root / "osm").mkdir()
        (self.root / "plateau/catalog.json").write_text(json.dumps({"tiles": [
            {"id": "53394611", "bounds": [139.75, 35.68, 139.76, 35.69]},
            {"id": "53394612", "bounds": [139.76, 35.68, 139.77, 35.69]},
        ]}))
        self.mesh = gzip.compress(glb(np.array([[0, 0, 0], [0, 3, 0], [1, 0, 2]], dtype="<f4"),
                                     np.array([[0, 1, 2]], dtype="<u4"), np.array([1], dtype="u1")))
        with sqlite3.connect(self.root / "plateau/buildings.sqlite3") as db:
            db.execute("CREATE TABLE meshes (tile, lod, body, etag)")
            self.mesh_etag = sha256(self.mesh).hexdigest()
            db.execute("INSERT INTO meshes VALUES (?,?,?,?)", ("53394611", "full", self.mesh, self.mesh_etag))
            db.execute("CREATE TABLE plans (tile, body, etag)")
            plan = gzip.compress(b'{"type":"FeatureCollection","features":[]}')
            db.execute("INSERT INTO plans VALUES (?,?,?)", ("53394611", plan, sha256(plan).hexdigest()))
        (self.root / "osm/tiles.json").write_text(json.dumps({"minzoom": 0, "maxzoom": 14}))
        self.tile = gzip.compress(b"sample mapbox tile")
        with sqlite3.connect(self.root / "osm/kanto.mbtiles") as db:
            db.execute("CREATE TABLE tiles (zoom_level, tile_column, tile_row, tile_data)")
            db.execute("INSERT INTO tiles VALUES (?,?,?,?)", (3, 7, 5, self.tile))
        self.api = MapData(self.root)
        self.charges = []

    def request(self, path, parameters="", headers=None):
        return self.api.handle(path, parameters, headers or {}, self.charges.append)

    def test_plateau_discovery_and_mesh_cache(self):
        status, body, _, _ = self.request("/v1/plateau/tiles", "bbox=139.75,35.68,139.76,35.70")
        self.assertEqual(status, 200)
        self.assertEqual([t["id"] for t in json.loads(body)["tiles"]], ["53394611"])
        status, body, kind, headers = self.request("/v1/plateau/mesh", "tile=53394611")
        self.assertEqual((status, kind, body), (200, GLB, self.mesh))
        self.assertIn(("Content-Encoding", "gzip"), headers)
        decoded = gzip.decompress(body)
        self.assertEqual(struct.unpack_from("<4sII", decoded), (b"glTF", 2, len(decoded)))
        size, chunk = struct.unpack_from("<I4s", decoded, 12)
        self.assertEqual(chunk, b"JSON")
        contents = json.loads(decoded[20:20 + size])
        self.assertEqual(contents["accessors"][0]["count"], 3)
        self.assertEqual(contents["meshes"][0]["primitives"][0]["material"], 1)
        status, body, _, _ = self.request("/v1/plateau/mesh", "tile=53394611",
                                          {"If-None-Match": f'W/"{self.mesh_etag}"'})
        self.assertEqual((status, body), (304, b""))
        self.assertEqual(self.charges, [1, 8, 8])

    def test_mesh_uses_the_active_catalog_format(self):
        catalog_path = self.root / "plateau/catalog.json"
        catalog_path.write_text(json.dumps({"mesh_format": USDZ_FORMAT, "tiles": []}))
        payload = gzip.compress(b"PK USDZ")
        with sqlite3.connect(self.root / "plateau/buildings.sqlite3") as db:
            db.execute("UPDATE meshes SET body=?, etag=?", (payload, sha256(payload).hexdigest()))
        for query in ("tile=53394611", "tile=53394611&format=usdz"):
            status, body, kind, headers = self.request("/v1/plateau/mesh", query)
            self.assertEqual((status, body, kind), (200, payload, USDZ))
            self.assertIn(("Content-Encoding", "gzip"), headers)

    def test_exact_lod_selection_and_parts(self):
        (self.root / "plateau/catalog.json").write_text(json.dumps({"mesh_format": USDZ_FORMAT, "tiles": []}))
        detail = gzip.compress(b"PK separate LOD4 part")
        with sqlite3.connect(self.root / "plateau/buildings.sqlite3") as db:
            db.execute("INSERT INTO meshes VALUES (?,?,?,?)", ("53394611", "lod4:1", detail, sha256(detail).hexdigest()))
        self.assertEqual(self.request("/v1/plateau/mesh", "tile=53394611&lod=lod1")[1], self.mesh)
        self.assertEqual(self.request("/v1/plateau/mesh", "tile=53394611&lod=lod4&part=1")[:3], (200, detail, USDZ))
        for query, code in (("lod=lod3", 404), ("lod=lod4", 404), ("lod=full&part=1", 400),
                            ("lod=lod4&part=-1", 400)):
            with self.subTest(query=query), self.assertRaises(MapDataError) as error:
                self.request("/v1/plateau/mesh", f"tile=53394611&{query}")
            self.assertEqual(error.exception.status, code)

    def test_source_detail_resolves_inline_and_linked_surface_once(self):
        node = ElementTree.fromstring("""
            <gml:MultiSurface xmlns:gml="http://www.opengis.net/gml" xmlns:xlink="http://www.w3.org/1999/xlink">
              <gml:surfaceMember xlink:href="#roof"/>
              <gml:surfaceMember><gml:Polygon gml:id="roof">
                <gml:exterior><gml:LinearRing>
                  <gml:posList>35 139 2 35 140 2 36 139 2 35 139 2</gml:posList>
                </gml:LinearRing></gml:exterior>
              </gml:Polygon></gml:surfaceMember>
            </gml:MultiSurface>
        """)
        ids = {child.get(ID): child for child in node.iter() if child.get(ID)}
        surface, = polygons([node], ids)
        np.testing.assert_array_equal(coordinates(surface)[0], [[35, 139, 2], [35, 140, 2], [36, 139, 2]])
        node[0].set(HREF, "#missing")
        with self.assertRaisesRegex(ValueError, "Missing local CityGML surface"):
            list(polygons([node], ids))

    def test_osm_uses_north_origin(self):
        status, body, kind, headers = self.request("/v1/osm/tile", "z=3&x=7&y=2")
        self.assertEqual((status, kind, body), (200, MVT, self.tile))
        self.assertIn(("Content-Encoding", "gzip"), headers)
        status, body, _, _ = self.request("/v1/osm/tile", "z=3&x=7&y=5")
        self.assertEqual((status, body), (204, b""))
        self.assertEqual(self.charges, [4, 4])

    def test_building_plans_are_bounded_by_tile(self):
        status, body, kind, headers = self.request("/v1/plateau/buildings", "tile=53394611")
        self.assertEqual((status, kind), (200, "application/geo+json"))
        self.assertEqual(json.loads(gzip.decompress(body))["type"], "FeatureCollection")
        self.assertIn(("Content-Encoding", "gzip"), headers)
        self.assertEqual(self.charges, [6])

    def test_plateau_plan_winding_and_coordinates(self):
        element = ElementTree.fromstring("""
            <bldg:Building xmlns:bldg="http://www.opengis.net/citygml/building/2.0"
              xmlns:gml="http://www.opengis.net/gml" gml:id="bldg_fixture">
              <bldg:measuredHeight uom="m">12.1</bldg:measuredHeight>
              <bldg:lod0RoofEdge><gml:Polygon><gml:exterior><gml:LinearRing>
                <gml:posList>35 139 12 36 139 12 36 140 12 35 140 12</gml:posList>
              </gml:LinearRing></gml:exterior></gml:Polygon></bldg:lod0RoofEdge>
            </bldg:Building>""")
        feature = plan_feature(element)
        self.assertEqual(feature["id"], "bldg_fixture")
        self.assertEqual(feature["properties"], {"measured_height_m": 12.1, "geometry_source": "lod0RoofEdge"})
        self.assertEqual(feature["geometry"]["coordinates"], [[[139, 35], [140, 35], [140, 36],
                                                               [139, 36], [139, 35]]])

    def test_strict_coordinates_and_missing_data(self):
        for path, query, expected in [
            ("/v1/plateau/tiles", "bbox=NaN,35,140,36", (400, "invalid_bbox")),
            ("/v1/plateau/mesh", "tile=..%2F&lod=full", (400, "invalid_plateau_tile")),
            ("/v1/plateau/mesh", "tile=53394613&lod=overview", (404, "map_tile_not_found")),
            ("/v1/osm/tile", "z=3&x=8&y=2", (400, "invalid_tile")),
            ("/v1/osm/tile", "z=3&z=4&x=7&y=2", (400, "invalid_map_query")),
        ]:
            with self.subTest(path=path, query=query):
                with self.assertRaises(MapDataError) as caught:
                    self.request(path, query)
                self.assertEqual((caught.exception.status, caught.exception.code), expected)
        (self.root / "osm/kanto.mbtiles").unlink()
        with self.assertRaises(MapDataError) as caught:
            self.request("/v1/osm/tile", "z=3&x=7&y=2")
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "map_data_unavailable"))


if __name__ == "__main__":
    unittest.main()
