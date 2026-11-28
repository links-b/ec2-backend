from io import BytesIO
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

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
