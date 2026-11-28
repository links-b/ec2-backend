import struct
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
import unittest
from unittest.mock import Mock, patch

import numpy as np
import zstandard as zstd

from ec2_blocks import BLOCK, pread_exact, read_block, write_pack


class RasterBlockReadTests(unittest.TestCase):
    def test_round_trips_random_full_and_partial_int16_blocks(self):
        rng = np.random.default_rng(321)
        original = rng.integers(-32768, 32767, (300, 300), dtype="<i2")
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "random.zstb"
            write_pack(path, original)
            with path.open("rb") as source:
                decoder = zstd.ZstdDecompressor()
                for row, col in ((0, 0), (0, 1), (1, 0), (1, 1)):
                    decoded = read_block(source.fileno(), decoder, row, col, original.dtype, edge=300)
                    np.testing.assert_array_equal(decoded, original[row * BLOCK:(row + 1) * BLOCK,
                                                                    col * BLOCK:(col + 1) * BLOCK])

    def test_rejects_excessive_offset_before_reading_compressed_bytes(self):
        size = BLOCK * BLOCK + 1025
        with TemporaryFile() as pack:
            pack.write(struct.pack("<QQ", 16, 16 + size))
            pack.truncate(16 + size)
            pack.flush()
            decoder = Mock()
            with patch("ec2_blocks.pread_exact", wraps=pread_exact) as read:
                with self.assertRaisesRegex(ValueError, "Compressed block exceeds"):
                    read_block(pack.fileno(), decoder, 0, 0, np.dtype("|u1"), edge=BLOCK)
                read.assert_called_once_with(pack.fileno(), 16, 0)
                decoder.decompress.assert_not_called()

    def test_rejects_inconsistent_declared_output_before_decompression(self):
        compressed = zstd.ZstdCompressor().compress(b"a" * 4096)
        with TemporaryFile() as pack:
            pack.write(struct.pack("<QQ", 16, 16 + len(compressed)) + compressed)
            pack.flush()
            decoder = Mock()
            with self.assertRaisesRegex(ValueError, "Invalid Zstandard block header"):
                read_block(pack.fileno(), decoder, 0, 0, np.dtype("|u1"), edge=32)
            decoder.decompress.assert_not_called()

    def test_accepts_an_unknown_content_size_when_output_is_bounded(self):
        original = bytes(range(64))
        compressed = zstd.ZstdCompressor(write_content_size=False).compress(original)
        with TemporaryFile() as pack:
            pack.write(struct.pack("<QQ", 16, 16 + len(compressed)) + compressed)
            pack.flush()
            decoded = read_block(pack.fileno(), zstd.ZstdDecompressor(), 0, 0, np.dtype("|u1"), edge=8)
            self.assertEqual(decoded.tobytes(), original)
