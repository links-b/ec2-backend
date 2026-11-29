import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ec2_run_lightmaps as lighting


class LightingBatchTests(unittest.TestCase):
    def test_release_can_expand_coverage_at_the_same_time(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            slot = '20261128T040000Z'
            args = SimpleNamespace(ktx='ktx', encode_threads=2, encode_workers=1, keep_slots=2)

            def encode(script, *values):
                self.assertEqual(script, 'ec2_encode_lightmap.py')
                root = values[values.index('--output') + 1]
                (root / 'slots').mkdir(parents=True)
                baked = values[values.index('--baked') + 1]
                (root / 'geometry.sqlite3').write_bytes(Path(baked).name.encode())
                (root / 'slots' / f'{slot}.sqlite3').write_bytes(b'lighting')

            with patch.object(lighting, 'run', side_effect=encode) as encode_call:
                first, first_hash = lighting.assemble(output, [], ['pilot.npz'], slot, 'pilot', args)
                full, full_hash = lighting.assemble(output, [], ['full.npz'], slot, 'full', args)
                repeated, _ = lighting.assemble(output, [], ['full.npz'], slot, 'full', args)
            self.assertNotEqual(first, full)
            self.assertNotEqual(first_hash, full_hash)
            self.assertEqual(repeated, full)
            self.assertEqual(encode_call.call_count, 2)

    def test_incomplete_prt_release_never_qualifies_for_publication(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            slot = "20261128T040000Z"
            (root / "slots").mkdir()
            (root / "geometry.sqlite3").write_bytes(b"geometry")
            with sqlite3.connect(root / "slots" / f"{slot}.sqlite3") as db:
                db.execute("CREATE TABLE tiles (tile TEXT)")
                db.execute("INSERT INTO tiles VALUES ('53394611')")
                db.execute("CREATE TABLE textures (asset TEXT)")
                db.commit()
                with self.assertRaisesRegex(ValueError, "expected lighting tiles"):
                    lighting.validate_prt_release(root, slot, ["53394611", "53394612"])
                with self.assertRaisesRegex(ValueError, "texture variants"):
                    lighting.validate_prt_release(root, slot, ["53394611"])
                db.executemany("INSERT INTO textures VALUES (?)", [(name,) for name in ("b", "g", "bp", "gp")])
            lighting.validate_prt_release(root, slot, ["53394611"])

    def test_manifest_published_after_content_and_current_pointer_last(self):
        with TemporaryDirectory() as directory:
            release = Path(directory) / 'release'
            (release / 'slots').mkdir(parents=True)
            (release / 'geometry.sqlite3').write_bytes(b'geometry')
            (release / 'slots' / '20261128T040000Z.sqlite3').write_bytes(b'textures')
            revision = lighting.write_manifest(release)
            uploads = []

            def upload(command, **_):
                path, destination = command[-2:]
                uploads.append((destination, Path(path).read_bytes()))

            with patch.object(lighting.subprocess, 'run', side_effect=upload):
                lighting.publish('private-bucket', release, revision)
            self.assertTrue(uploads[-2][0].endswith('/manifest.json'))
            self.assertIn(f'/lighting/releases/{revision}/', uploads[-2][0])
            self.assertTrue(uploads[-1][0].endswith('/current.json'))
            self.assertEqual(json.loads(uploads[-1][1]), {'manifest_sha256': revision})
            self.assertEqual(len(uploads), 4)
