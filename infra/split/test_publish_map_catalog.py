from base64 import b64encode
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from publish_map_catalog import CATALOGS, KEY, STAMP, configured_bucket, export, publish

installer_spec = spec_from_file_location("static_data_installer", Path(__file__).with_name("install-static-data.py"))
installer = module_from_spec(installer_spec)
installer_spec.loader.exec_module(installer)


class CatalogPublicationTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.catalogs = {
            "plateau": {"dataset": "東京", "tiles": [{"id": "53394611", "bounds": [139, 35, 140, 36]}]},
            "osm": {"format": "mvt", "attribution": "© OpenStreetMap contributors"},
        }
        self.release = self.make_release(self.catalogs)
        self.revision = self.release.name
        (self.root / "map-data").symlink_to(self.release, target_is_directory=True)

    def make_release(self, catalogs):
        values = {
            path: json.dumps(catalogs[name], ensure_ascii=False).encode() + b"\n"
            for name, path in CATALOGS.items()
        }
        entries = [
            {"path": path, "bytes": len(body), "sha256": sha256(body).hexdigest()} for path, body in values.items()
        ]
        manifest = json.dumps({"files": entries}).encode()
        release = self.root / ".static-releases" / "map" / sha256(manifest).hexdigest()
        release.mkdir(parents=True)
        (release / "manifest.json").write_bytes(manifest)
        for path, body in values.items():
            file = release / path
            file.parent.mkdir(parents=True)
            file.write_bytes(body)
        return release

    def test_export_preserves_both_catalogs(self):
        revision, body = export(self.root, self.revision)
        self.assertEqual(revision, self.revision)
        self.assertIn("東京".encode(), body)
        self.assertEqual(json.loads(body), {"schema": 1, "map_manifest_sha256": revision, **self.catalogs})

    def test_refuse_unexpected_or_tampered_release(self):
        with self.assertRaisesRegex(ValueError, "Unexpected active map release"):
            export(self.root, "0" * 64)
        (self.release / "osm/tiles.json").write_text('{"format":"mvt"}')
        with self.assertRaisesRegex(ValueError, "Map catalog checksum mismatch"):
            export(self.root)

    def test_s3_receives_one_checksummed_object(self):
        def verify(args, **kwargs):
            self.assertEqual(args[1:3], ["s3api", "put-object"])
            self.assertEqual(args[args.index("--key") + 1], KEY)
            payload = Path(args[args.index("--body") + 1]).read_bytes()
            self.assertEqual(args[args.index("--checksum-sha256") + 1],
                             b64encode(sha256(payload).digest()).decode())
            self.assertEqual(args[args.index("--metadata") + 1], f"map-manifest-sha256={self.revision}")
            self.assertEqual(len(json.loads(payload)), 4)

        with patch("publish_map_catalog.subprocess.run", side_effect=verify) as aws:
            publish("catalog-bucket", self.root)
        aws.assert_called_once()

    def test_unconfigured_hosts_skip_upload(self):
        self.assertIsNone(configured_bucket(self.root / "nonexistent"))

    def test_preflight_leaves_active_map_unchanged_on_oversize(self):
        too_large = {**self.catalogs, "plateau": {**self.catalogs["plateau"], "label": "東" * 170000}}
        candidate = self.make_release(too_large)
        with patch.object(installer, "ROOT", self.root), patch.object(installer, "configured_bucket",
            return_value="catalog-bucket"), patch.object(installer, "publish") as upload:
            with self.assertRaisesRegex(ValueError, "exceeds the Lambda response size limit"):
                installer.activate("map-bucket", "map", candidate.name, candidate.parent)
        upload.assert_not_called()
        self.assertEqual((self.root / "map-data").resolve(), self.release)

    def test_failed_upload_is_retried_once_then_stamped(self):
        candidate = self.make_release({**self.catalogs, "plateau": {**self.catalogs["plateau"], "label": "new"}})
        with patch("publish_map_catalog.subprocess.run") as aws:
            self.assertTrue(publish("catalog-bucket", self.root))
            stamp = self.release.parent / STAMP
            previous = stamp.read_bytes()
            aws.side_effect = [CalledProcessError(1, "aws"), None]
            with patch.object(installer, "ROOT", self.root), patch.object(installer, "configured_bucket",
                return_value="catalog-bucket"):
                with self.assertRaises(CalledProcessError):
                    installer.activate("map-bucket", "map", candidate.name, candidate.parent)
            self.assertEqual((self.root / "map-data").resolve(), candidate)
            self.assertTrue(self.release.is_dir())
            self.assertEqual(stamp.read_bytes(), previous)
            self.assertTrue(publish("catalog-bucket", self.root))
            self.assertFalse(publish("catalog-bucket", self.root))
        self.assertEqual(json.loads(stamp.read_bytes())["revision"], candidate.name)
        self.assertEqual(aws.call_count, 3)

    def test_asset_packs_precede_the_catalog_and_upgrade_the_stamp(self):
        operations = []
        with patch("publish_map_catalog.subprocess.run", side_effect=lambda *_a, **_k: operations.append("pointer")):
            self.assertTrue(publish("catalog-bucket", self.root, assets_enabled=False))
            with patch("publish_plateau_assets.publish_assets", side_effect=ValueError("asset failure")):
                with self.assertRaisesRegex(ValueError, "asset failure"):
                    publish("catalog-bucket", self.root, assets_enabled=True)
            self.assertEqual(operations, ["pointer"])
            with patch("publish_plateau_assets.publish_assets", side_effect=lambda *_a: operations.append("assets")):
                self.assertTrue(publish("catalog-bucket", self.root, assets_enabled=True))
                self.assertFalse(publish("catalog-bucket", self.root, assets_enabled=True))
        self.assertEqual(operations, ["pointer", "assets", "pointer"])
        self.assertEqual(json.loads((self.release.parent / STAMP).read_bytes())["assets_schema"], 1)


class LightingFileLimitTest(unittest.TestCase):
    def test_complete_tokyo_slot_fits_and_larger_files_remain_bounded(self):
        expected = {"geometry.sqlite3"}
        geometry = {"path": "geometry.sqlite3", "bytes": 662_089_728, "sha256": "0" * 64}
        slot = {"path": "slots/20261128T040000Z.sqlite3", "bytes": 3_569_967_104, "sha256": "1" * 64}
        installer.validate_files("lighting", [geometry, slot], expected)
        with self.assertRaisesRegex(ValueError, "exceeds its file size limit"):
            installer.validate_files("lighting", [geometry, {**slot, "bytes": 5 * 1024**3 + 1}], expected)
        with self.assertRaisesRegex(ValueError, "exceeds its file size limit"):
            installer.validate_files("lighting", [{**geometry, "bytes": 2 * 1024**3 + 1}, slot], expected)


if __name__ == "__main__":
    unittest.main()
