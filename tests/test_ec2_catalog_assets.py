from base64 import b64encode
import gzip
from hashlib import sha256
from io import BytesIO
import json
import unittest

from ec2_catalog_assets import PREFIX, PlateauAssets
from ec2_map_data import USDZ, USDZ_FORMAT, MapDataError


TILE = "53394611"
REVISION = "a" * 64


class FakeS3:
    def __init__(self):
        self.packs = {"plans": gzip.compress(b'{"type":"FeatureCollection","features":[]}'),
                      "overview": gzip.compress(b"glTF fixture")}
        self.calls = []
        self.bad_checksum = self.bad_body = self.bad_range = False

    def get_object(self, **request):
        self.calls.append(request)
        name = request["Key"].split("/")[-1]
        if name == "index.json":
            index = json.dumps({"schema": 1, "map_manifest_sha256": REVISION, "packs": {
                label: {"bytes": len(body), "tiles": {TILE: [0, len(body), sha256(body).hexdigest()]}}
                for label, body in self.packs.items()
            }}).encode()
            checksum = "" if self.bad_checksum else b64encode(sha256(index).digest()).decode()
            return {"ContentLength": len(index), "Body": BytesIO(index), "ChecksumSHA256": checksum}
        label = name.removesuffix(".pack")
        body = self.packs[label]
        expected = f"bytes=0-{len(body) - 1}"
        if request["Range"] != expected:
            raise AssertionError(request["Range"])
        corrupted = body[:-1] + bytes([body[-1] ^ 1]) if self.bad_body else body
        return {"ContentLength": len(body), "Body": BytesIO(corrupted),
                "ContentRange": "" if self.bad_range else f"bytes 0-{len(body) - 1}/{len(body)}"}


class CatalogAssetTest(unittest.TestCase):
    def setUp(self):
        self.client = FakeS3()
        self.api = PlateauAssets(self.client, "catalog")

    def serve(self, kind, fields=None, headers=None):
        return self.api.serve("/v1/plateau/" + kind, fields or {"tile": TILE}, REVISION, headers or {})

    def test_gzip_and_etag_match_existing_mesh_contract(self):
        status, body, content_type, headers = self.serve("mesh", {"tile": TILE, "lod": "overview"})
        self.assertEqual((status, body, content_type), (200, self.client.packs["overview"], "model/gltf-binary"))
        self.assertIn(("Content-Encoding", "gzip"), headers)
        self.assertEqual(dict(headers)["ETag"], f'"{sha256(body).hexdigest()}"')
        self.assertEqual(self.client.calls[0],
                         {"Bucket": "catalog", "Key": f"{PREFIX}/{REVISION}/index.json", "ChecksumMode": "ENABLED"})
        self.assertEqual(self.client.calls[1]["Key"], f"{PREFIX}/{REVISION}/overview.pack")

    def test_usdz_uses_the_same_gzip_range_contract(self):
        payload = gzip.compress(b"PK USDZ")
        self.client.packs["overview"] = payload
        args = ("/v1/plateau/mesh", {"tile": TILE, "lod": "overview", "format": "usdz"}, REVISION, {})
        with self.assertRaises(MapDataError):
            self.api.serve(*args)
        status, body, kind, headers = self.api.serve(*args, mesh_format=USDZ_FORMAT)
        self.assertEqual((status, body, kind), (200, payload, USDZ))
        self.assertIn(("Content-Encoding", "gzip"), headers)

    def test_conditional_request_skips_range_get(self):
        status, body, kind, headers = self.serve("buildings")
        self.assertEqual((status, body, kind), (200, self.client.packs["plans"], "application/geo+json"))
        validator = dict(headers)["ETag"]
        status, body, _, _ = self.serve("buildings", headers={"If-None-Match": validator})
        self.assertEqual((status, body), (304, b""))
        self.assertEqual(len(self.client.calls), 2)

    def test_bounds_and_verification(self):
        with self.assertRaises(MapDataError) as caught:
            self.serve("mesh", {"tile": TILE, "lod": "full"})
        self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid_plateau_tile"))
        with self.assertRaises(MapDataError) as caught:
            self.serve("buildings", {"tile": "53394612"})
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "map_tile_not_found"))

        for flag in ("bad_checksum", "bad_body", "bad_range"):
            with self.subTest(flag=flag):
                client = FakeS3()
                setattr(client, flag, True)
                with self.assertRaises(MapDataError) as caught:
                    PlateauAssets(client, "catalog").serve("/v1/plateau/buildings", {"tile": TILE}, REVISION, {})
                self.assertEqual((caught.exception.status, caught.exception.code), (503, "map_data_unavailable"))


if __name__ == "__main__":
    unittest.main()
