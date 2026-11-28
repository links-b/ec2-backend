from io import BytesIO
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ec2_frame_sync as transport
from ec2_format import name_at
from ec2_frame_sync import extract


class ShardTransportTests(unittest.TestCase):
    def test_extract_requires_exact_regular_pack_names(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "shard.tar"
            name = "000000-000000.wind.zstb"
            for entry in (name, "../outside.zstb"):
                with tarfile.open(archive, "w") as stream:
                    header = tarfile.TarInfo(entry)
                    header.size = 4
                    stream.addfile(header, BytesIO(b"pack"))
                if entry == name:
                    extract(archive, root, {name})
                    self.assertEqual((root / name).read_bytes(), b"pack")
                else:
                    with self.assertRaises(ValueError):
                        extract(archive, root, {name})

    def test_failed_newest_slot_does_not_block_another_available_slot(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            now = 180_000
            newest, previous = name_at(now), name_at(now - 1800)
            retries = {}

            def transfer(_bucket, _root, slot, _pool):
                if slot == newest:
                    raise OSError("Incomplete shard")

            with (
                patch.object(transport, "current_slot", return_value=now),
                patch.object(transport, "available", return_value={newest, previous}),
                patch.object(transport, "mirror", side_effect=transfer) as mirror,
            ):
                self.assertTrue(transport.cycle("bucket", root, "mirror", None, False, retries))
                self.assertEqual([call.args[2] for call in mirror.call_args_list], [newest, previous])
                self.assertIn(newest, retries)
