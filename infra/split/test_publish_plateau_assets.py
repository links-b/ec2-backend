from base64 import b64encode
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from publish_plateau_assets import PREFIX, publish_assets


class AssetPublicationTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name).resolve()
        release = root / "source"
        directory = release / "plateau"
        directory.mkdir(parents=True)
        tiles = ("53394611", "53394612")
        self.plans = {tile: gzip.compress(f"plan {tile}".encode()) for tile in tiles}
        self.meshes = {tile: gzip.compress(f"glTF {tile}".encode()) for tile in tiles}
        database = directory / "buildings.sqlite3"
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE plans(tile, body, etag)")
            db.execute("CREATE TABLE meshes(tile, lod, body, etag)")
            db.executemany("INSERT INTO plans VALUES (?,?,?)",
                           ((tile, body, sha256(body).hexdigest()) for tile, body in self.plans.items()))
            db.executemany("INSERT INTO meshes VALUES (?,?,?,?)",
                           ((tile, "overview", body, sha256(body).hexdigest()) for tile, body in self.meshes.items()))
        catalog = directory / "catalog.json"
        catalog.write_text(json.dumps({"tiles": [{"id": tile} for tile in tiles]}))
        manifest = json.dumps({"files": [
            {"path": path.relative_to(release).as_posix(), "bytes": path.stat().st_size,
             "sha256": sha256(path.read_bytes()).hexdigest()} for path in (catalog, database)
        ]}).encode()
        (release / "manifest.json").write_bytes(manifest)
        self.release = release.rename(root / sha256(manifest).hexdigest())

    def test_ranges_and_publish_index_last(self):
        uploaded = {}

        def put(args, **_kwargs):
            key = args[args.index("--key") + 1]
            self.assertTrue(key.startswith(f"{PREFIX}/{self.release.name}/"))
            body = Path(args[args.index("--body") + 1]).read_bytes()
            self.assertEqual(b64encode(sha256(body).digest()).decode(), args[args.index("--checksum-sha256") + 1])
            uploaded[key.split("/")[-1]] = body

        with patch("publish_plateau_assets.subprocess.run", side_effect=put):
            publish_assets("valid-catalog", self.release)
        self.assertEqual(list(uploaded), ["plans.pack", "overview.pack", "index.json"])
        index = json.loads(uploaded["index.json"])
        self.assertEqual(index["map_manifest_sha256"], self.release.name)
        for label, expected in (("plans", self.plans), ("overview", self.meshes)):
            pack = uploaded[label + ".pack"]
            details = index["packs"][label]
            self.assertEqual(details["bytes"], len(pack))
            for tile, (offset, length, etag) in details["tiles"].items():
                self.assertEqual(pack[offset:offset + length], expected[tile])
                self.assertEqual(etag, sha256(expected[tile]).hexdigest())

    def test_tamper_and_oversize_prevent_any_upload(self):
        with patch("publish_plateau_assets.subprocess.run") as put:
            with patch("publish_plateau_assets.MAX_ASSET_BODY", 1):
                with self.assertRaisesRegex(ValueError, "Unsuitable binary asset"):
                    publish_assets("valid-catalog", self.release)
            (self.release / "plateau/catalog.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "catalog checksum"):
                publish_assets("valid-catalog", self.release)
        put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
