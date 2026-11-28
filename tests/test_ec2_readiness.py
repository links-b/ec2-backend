import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import numpy as np

import ec2_readiness as readiness
from ec2_format import INTERVAL, LAYERS, SLOT_COUNT, name_at, oldest_slot, time_of


class ReadinessTests(unittest.TestCase):
    def test_raster_checks_complete_recent_window_and_both_edges(self):
        now = time_of('20261128T153000Z')
        end = now - 2 * INTERVAL
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for stamp in range(oldest_slot(end), end + INTERVAL, INTERVAL):
                index = root / name_at(stamp) / 'index.json'
                index.parent.mkdir()
                index.touch()
            with patch.object(readiness, 'current_slot', return_value=now), patch.object(
                    readiness, 'read_window', return_value=np.zeros((2, 2))) as sample:
                readiness.check_raster(root)
                self.assertEqual(sample.call_count, 2 * len(LAYERS))
                self.assertEqual({entry.args[0] for entry in sample.call_args_list}, {end, oldest_slot(end)})
            with patch.object(readiness, 'current_slot', return_value=now + INTERVAL):
                with self.assertRaisesRegex(ValueError, f'{SLOT_COUNT}-slot'):
                    readiness.check_raster(root)
            (root / name_at(end - INTERVAL) / 'index.json').unlink()
            with patch.object(readiness, 'current_slot', return_value=now):
                with self.assertRaises(ValueError):
                    readiness.check_raster(root)

    def test_lighting_detects_missing_matching_mesh_and_recovers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'slots').mkdir()
            with sqlite3.connect(root / 'slots/20261128T150000Z.sqlite3') as db:
                db.execute('CREATE TABLE tiles (tile, metadata)')
                db.execute('CREATE TABLE textures (tile, surface, atlas, format, body)')
                db.execute('INSERT INTO tiles VALUES (?,?)', ('53394611', '{"atlas":"a","surfaces":{"ground":{}}}'))
                db.execute('INSERT INTO textures VALUES (?,?,?,?,?)',
                           ('53394611', 'ground', 'a', 'ktx2', readiness.KTX2_MAGIC))
            with sqlite3.connect(root / 'geometry.sqlite3') as db:
                db.execute('CREATE TABLE meshes (tile, surface, atlas, body)')
                db.execute('INSERT INTO meshes VALUES (?,?,?,?)', ('53394611', 'ground', 'a', readiness.GZIP))
            readiness.check_lighting(root)
            (root / 'geometry.sqlite3').unlink()
            with self.assertRaises(FileNotFoundError):
                readiness.check_lighting(root)

    def test_cache_bounds_probe_rate_and_recovers_after_failure(self):
        report = readiness.DataReadiness('.', '.', '.', '.')
        with patch.object(readiness, 'monotonic', side_effect=[1, 1, 1, 2, 32, 32, 32]), patch.object(
                report, 'probes', (('raster', lambda _: None, Path('.')),
                                     ('maps', Mock(side_effect=[FileNotFoundError, None]), Path('.')))):
            self.assertEqual(report.unavailable(), ('maps',))
            self.assertEqual(report.unavailable(), ('maps',))
            self.assertEqual(report.unavailable(), ())
