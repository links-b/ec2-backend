import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ec2_format import INTERVAL, SLOT_COUNT, name_at
from ec2_publish_snapshot_catalog import document, publish


class PublisherTests(unittest.TestCase):
    def test_publishes_full_window_once_and_does_not_overwrite_on_gap(self):
        now = 1_800_000_000
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index in range(SLOT_COUNT):
                slot = root / name_at(now - index * INTERVAL)
                slot.mkdir()
                (slot / "index.json").write_text('{"source":"msm","shards":["not public"]}')
            with patch("ec2_publish_snapshot_catalog.current_slot", return_value=now), \
                 patch("ec2_snapshot_catalog.latest_window", return_value=now), \
                 patch("ec2_publish_snapshot_catalog.subprocess.run") as command:
                payload = json.loads(document(root))
                self.assertEqual(len(payload["slots"]), SLOT_COUNT)
                self.assertEqual(payload["slots"][name_at(now)]["source"], "msm")
                self.assertNotIn("shards", payload["slots"][name_at(now)])
                previous = publish("test-catalog-bucket", root)
                self.assertEqual(publish("test-catalog-bucket", root, previous), previous)
                (root / name_at(now - INTERVAL) / "index.json").unlink()
                with self.assertRaises(ValueError):
                    publish("test-catalog-bucket", root, previous)
                command.assert_called_once()
