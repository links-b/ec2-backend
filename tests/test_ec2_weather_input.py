import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

import ec2_ingest as ingest
from ec2_cpu_archive import freeze_jma
from ec2_weather_input import MAX_JMA_BYTES, read_cloud, read_jma
from regional_store import FORCING_SIZE


def forecast(path, stamps):
    values = np.zeros((len(stamps), FORCING_SIZE, FORCING_SIZE, 5), dtype="f4")
    np.savez(path, stamps=np.array(stamps, dtype="i8"), data=values)


class WeatherInputTests(unittest.TestCase):
    def test_stale_frozen_file_does_not_poison_subsequent_attempts(self):
        with TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ("live.npz", "frozen.npz"))
            forecast(source, [1800, 3600])
            forecast(target, [1800, 3600])
            with self.assertRaisesRegex(ValueError, "does not cover"):
                freeze_jma(source, target, 5400)
            self.assertFalse(target.exists())
            forecast(source, [3600, 7200])
            self.assertEqual(freeze_jma(source, target, 5400), target)
            self.assertEqual(read_jma(target, 5400)[0].tolist(), [3600, 7200])

    def test_invalid_upload_preserves_live_forecast_until_valid_replacement(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            target, uploaded = root / "jma-msm.npz", root / "candidate.npz"
            forecast(target, [1800, 3600])
            uploaded.write_bytes(b"invalid")
            etags = {}

            def s3(operation, *arguments):
                if operation == "head-object":
                    return {"ETag": '"immutable"', "ContentLength": uploaded.stat().st_size, "LastModified": "now"}
                self.assertEqual(arguments[-3:-1], ("--if-match", '"immutable"'))
                Path(arguments[-1]).write_bytes(uploaded.read_bytes())
                return {}

            with (
                patch.object(ingest, "INPUTS", root),
                patch.object(ingest, "aws", side_effect=s3),
                patch.object(ingest, "current_slot", return_value=3600),
            ):
                with self.assertRaises(ValueError):
                    ingest.stage_weather_file(etags, target.name, MAX_JMA_BYTES)
                self.assertEqual(read_jma(target)[0].tolist(), [1800, 3600])
                self.assertFalse(etags)
                forecast(uploaded, [3600, 5400])
                ingest.stage_weather_file(etags, target.name, MAX_JMA_BYTES)
                self.assertEqual(read_jma(target)[0].tolist(), [3600, 5400])
                self.assertIn(target.name, etags)

    def test_invalid_cloud_metadata_does_not_become_a_cloud_snapshot(self):
        with TemporaryDirectory() as directory:
            cloud = Path(directory) / "cloud.bin"
            meta = json.dumps({"observed": "2026-11-28T04:00:00+00:00", "size": 1, "span": 42,
                               "cloud_depth_max_m": 3200, "wind": [[0, 0]]}).encode()
            cloud.write_bytes(struct.pack("<I", len(meta)) + meta + bytes(4))
            with self.assertRaisesRegex(ValueError, "Invalid cloud"):
                read_cloud(cloud)

    def test_cloud_metadata_requires_the_same_number_types_that_renderers_use(self):
        with TemporaryDirectory() as directory:
            cloud = Path(directory) / "cloud.bin"
            metadata = {"observed": "2026-11-28T04:00:00+00:00", "size": 1, "span": 42,
                        "cloud_depth_max_m": 3200, "wind": [[0, 0], [1.2, 0], [2, 0]]}

            def save():
                encoded = json.dumps(metadata).encode()
                cloud.write_bytes(struct.pack("<I", len(encoded)) + encoded + bytes(4))

            save()
            self.assertEqual(read_cloud(cloud)[1], 1795838400)
            for key, invalid in (("span", "42"), ("cloud_depth_max_m", True), ("wind", [["2", 0]] * 3)):
                with self.subTest(key=key), patch.dict(metadata, {key: invalid}):
                    save()
                    with self.assertRaisesRegex(ValueError, "Invalid cloud"):
                        read_cloud(cloud)
