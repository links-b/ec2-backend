from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from publish_map_catalog import CATALOGS, KEY, export, publish, publish_if_configured


class CatalogPublicationTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.catalogs = {
            "plateau": {"dataset": "東京", "tiles": [{"id": "53394611", "bounds": [139, 35, 140, 36]}]},
            "osm": {"format": "mvt", "attribution": "© OpenStreetMap contributors"},
        }
        values = {
            path: json.dumps(self.catalogs[name], ensure_ascii=False).encode() + b"\n"
            for name, path in CATALOGS.items()
        }
        entries = [
            {"path": path, "bytes": len(body), "sha256": sha256(body).hexdigest()} for path, body in values.items()
        ]
        manifest = json.dumps({"files": entries}).encode()
        self.revision = sha256(manifest).hexdigest()
        self.release = self.root / ".static-releases" / "map" / self.revision
        self.release.mkdir(parents=True)
        (self.root / "map-data").symlink_to(self.release, target_is_directory=True)
        (self.release / "manifest.json").write_bytes(manifest)
        for path, body in values.items():
            file = self.release / path
            file.parent.mkdir(parents=True)
            file.write_bytes(body)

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
        with patch("publish_map_catalog.publish") as upload:
            publish_if_configured(self.root, self.revision, self.root / "nonexistent")
        upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
