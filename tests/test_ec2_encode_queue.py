import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import zstandard as zstd

from ec2_encode_lightmap import KTX_MAGIC, encode_tile, png
from ec2_encode_queue import EncoderBatch
from ec2_encode_worker import (checksum, decode_bake, decode_geometry, decode_result, geometry_header, job_digest,
                               result_archive, result_key)

SLOT = "20261128T040000Z"
TILE = "53394611"
ATLAS = "a" * 64
BATCH = "b" * 64
MESH = {"tile": TILE, "atlas": ATLAS, "surfaces": {
    name: {"height": 4, "width": 4, "valid_texels": 16} for name in ("building", "ground")}}
SOURCE = {"tile": TILE, "atlas": ATLAS, "slot": "2026-11-28T04:00:00+00:00",
          "samples_per_texel": 64, "maximum_diffuse_bounces": 8, "context_m": 22000, "weather": {}}


class EncoderProtocolTests(unittest.TestCase):
    def test_job_has_content_address_and_checks_tile_geometry_and_pixels(self):
        with TemporaryDirectory() as directory:
            bake = Path(directory) / "orig.npz"
            received = Path(directory) / "received.npz"
            mask = np.ones((4, 4), dtype=bool)
            light = np.ones((4, 4, 3), dtype=np.float16)
            np.savez(bake, metadata=json.dumps(SOURCE), ground=light, building=light,
                     ground_valid=mask, building_valid=mask)
            header = geometry_header(SLOT, MESH)
            blob = zstd.ZstdCompressor().compress(bake.read_bytes())
            self.assertEqual(decode_geometry(header, TILE), (SLOT, MESH))
            self.assertEqual(decode_bake(blob, received, SLOT, MESH), SOURCE)
            self.assertNotEqual(job_digest(blob, header), job_digest(blob + b"another", header))
            self.assertNotEqual(job_digest(blob, header), job_digest(blob, header + "other"))
            with self.assertRaisesRegex(ValueError, "slot or atlas"):
                decode_bake(blob, received, "20261128T043000Z", MESH)
            with self.assertRaisesRegex(ValueError, "frame length"):
                decode_bake(zstd.ZstdCompressor(write_content_size=False).compress(bake.read_bytes()),
                            received, SLOT, MESH)

    def test_result_archive_round_trips_delivery_payloads(self):
        def fake_ktx(_bin, _source, _dest, _threads, w, h):
            return KTX_MAGIC + struct.pack("<9I", 166, 1, w, h, 0, 0, 1, 3, 2)

        with TemporaryDirectory() as directory:
            bake = Path(directory) / "tile.npz"
            mask = np.ones((4, 4), dtype=bool)
            light = np.ones((4, 4, 3), dtype=np.float16)
            np.savez(bake, ground=light, building=light, ground_valid=mask, building_valid=mask)
            with patch("ec2_encode_lightmap.ktx2", fake_ktx):
                tile, rows, metadata = encode_tile(SLOT, TILE, bake, SOURCE, MESH, "ktx", 1)
            payload = result_archive(tile, rows, metadata)
            actual_tile, actual_rows, _ = decode_result(payload, tile, ATLAS, SLOT, MESH, SOURCE)
            self.assertEqual(actual_tile, tile)
            self.assertEqual(set(actual_rows), set(rows))
            altered = [(t, a, s, f, png(np.zeros((1, 1, 3), dtype="u1")) if f == "png" else b, e)
                       for t, a, s, f, b, e in rows]
            with self.assertRaisesRegex(ValueError, "metadata does not match"):
                decode_result(result_archive(tile, altered, metadata), tile, ATLAS, SLOT, MESH, SOURCE)

    def test_resume_skips_completed_result_and_missing_batch_times_out(self):
        with TemporaryDirectory() as directory:
            bake = Path(directory) / "input.npz"
            bake.write_bytes(b"test thermal data")
            batch = EncoderBatch("private-encoder", BATCH, SLOT, {TILE: (bake, SOURCE)}, {(TILE, ATLAS): MESH})
            with patch("ec2_encode_queue.aws", return_value={}) as aws:
                _, target = batch.submit(TILE, set())
                self.assertEqual(aws.call_count, 1)
                args = aws.call_args.args
                self.assertEqual(result_key(args[args.index("--key") + 1]), target)
                self.assertEqual(len(args[args.index("--checksum-sha256") + 1]), len(checksum(b"a")))
                batch.submit(TILE, {target})
                self.assertEqual(aws.call_count, 1)
                with patch("ec2_encode_queue.RESULT_WAIT_SECONDS", 0), self.assertRaisesRegex(TimeoutError, "1 encode"):
                    batch.dispatch()
