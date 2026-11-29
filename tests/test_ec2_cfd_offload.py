from hashlib import sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from ec2_cfd_archive import _compute_patches
from ec2_cfd_offload import download, offload, try_operation
from ec2_cfd_patch import (BLEND, PATCH_SIZE, SIDE, checksum, job_key, pack_job, pack_result,
                           result_key, unpack_job, unpack_result)

STAMP = 1795838400
TASK = (21120, 22400)
WIND = (4.5, 2., .1)


def input_roofs():
    roof = np.zeros((SIDE, SIDE), dtype="<f4")
    roof[60:120, 40:90] = 40
    return roof


def job():
    body = pack_job(TASK, input_roofs(), WIND, STAMP, 10)
    digest = sha256(body).digest()
    return job_key(STAMP, TASK, digest), body, digest


class CfdOffloadTests(unittest.TestCase):
    def test_job_is_bound_to_slot_patch_solver_input_and_safe_arrays(self):
        key, body, _ = job()
        task, roofs, wind, steps, _ = unpack_job(body, key)
        self.assertEqual((task, tuple(wind), steps), (TASK, WIND, 10))
        np.testing.assert_array_equal(roofs, input_roofs())
        for corrupt in (key.replace("22400", "22528"), key.replace(str(STAMP), str(STAMP + 1800))):
            with self.assertRaisesRegex(ValueError, "job inputs"):
                unpack_job(body, corrupt)
        with self.assertRaisesRegex(ValueError, "job identity"):
            unpack_job(body[:-1], key)
        bad = input_roofs()
        bad[0, 0] = np.nan
        wire = pack_job(TASK, bad, WIND, STAMP, 10)
        with self.assertRaisesRegex(ValueError, "job inputs"):
            unpack_job(wire, job_key(STAMP, TASK, sha256(wire).digest()))

    def test_result_preserves_signed_wind_units_mask_and_continuity(self):
        _, _, digest = job()
        field = np.arange(PATCH_SIZE**2, dtype="<i2").reshape((PATCH_SIZE, PATCH_SIZE))
        field[0, :2] = [-32768, -71]
        diagnostics = .090, .000009
        encoded = pack_result(digest, (TASK, field, diagnostics))
        origin, decoded, diag = unpack_result(encoded, TASK, digest)
        self.assertEqual(origin, (TASK[0] - BLEND, TASK[1] - BLEND))
        self.assertEqual(diag, diagnostics)
        np.testing.assert_array_equal(decoded, field)
        with self.assertRaisesRegex(ValueError, "match"):
            unpack_result(encoded, TASK, b"0"*32)
        self.assertEqual(unpack_result(pack_result(digest, (TASK, None, "continuity")), TASK, digest),
                         (TASK, None, "continuity"))

    def test_gateway_validates_download_includes_s3_full_checksum(self):
        key, _, digest = job()
        encoded = pack_result(digest, (TASK, None, "continuity"))
        original = encoded
        with TemporaryDirectory() as outer:
            def fake_aws(operation, *args):
                if operation == "get-object":
                    self.assertIn(f"bytes=0-{len(encoded)-1}", args)
                    self.assertTrue(Path(args[-1]).is_relative_to(outer))
                    Path(args[-1]).write_bytes(encoded)
                    return {"ETag": '"version"'}
                self.assertEqual(args[-1], '"version"')
                return {"ContentLength": len(encoded), "ChecksumSHA256": checksum(original)}
            with patch("ec2_cfd_offload.TemporaryDirectory", side_effect=lambda: TemporaryDirectory(dir=outer)), \
                    patch("ec2_cfd_offload.aws", side_effect=fake_aws):
                self.assertEqual(download("bucket", result_key(key), len(encoded), TASK, digest),
                                 (TASK, (TASK, None, "continuity")))
                encoded = encoded[:-3] + b"bad"
                self.assertIsNone(try_operation(download, "bucket", result_key(key), len(encoded), TASK, digest))

    def test_unavailable_spool_yields_no_remote_results(self):
        with patch("ec2_cfd_offload.aws", side_effect=subprocess.TimeoutExpired("aws", 12)):
            self.assertEqual(offload("bucket", {TASK: (input_roofs(), WIND)}, STAMP, 10), {})

    def test_capacity_guard_never_enables_without_regular_lambda_headroom(self):
        guard = Path(__file__).resolve().parents[1] / "infra/cfd-lambda/set-worker.sh"
        with TemporaryDirectory() as folder:
            stub = Path(folder) / "aws"
            stub.write_text('''#!/bin/bash
case "$1/$2" in
    cloudformation/describe-stacks)
        printf '%s\n' '[{"ParameterKey":"EnableWorker","ParameterValue":"false"},'
        printf '%s\n' '{"ParameterKey":"MaximumWorkers","ParameterValue":"4"}]'
        ;;
    lambda/get-account-settings) printf '%s\n' "$CFD_TEST_CAPACITY" ;;
    lambda/list-event-source-mappings) printf '%s\n' "$CFD_TEST_MAPPINGS" ;;
    cloudformation/update-stack) touch "$CFD_TEST_MARKER" ;;
    *) exit 5 ;;
esac
''')
            stub.chmod(0o755)
            marker = stub.with_name("update")
            env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}", "CFD_TEST_MARKER": str(marker)}
            mappings = '{"EventSourceMappings":[{"State":"Disabled","ScalingConfig":{"MaximumConcurrency":48}}]}'
            for available, live in (("110", mappings), ("114", '{"EventSourceMappings":[{}]}')):
                failed = subprocess.run(["bash", str(guard), "cfd", "true"],
                                        env={**env, "CFD_TEST_CAPACITY": available, "CFD_TEST_MAPPINGS": live},
                                        capture_output=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertFalse(marker.exists())
            subprocess.run(["bash", str(guard), "cfd", "true"],
                           env={**env, "CFD_TEST_CAPACITY": "114", "CFD_TEST_MAPPINGS": mappings}, check=True)
            self.assertTrue(marker.exists())

    def test_mix_restores_plan_order_and_solves_missing_remote_prepared_patch(self):
        class LocalPool:
            @staticmethod
            def map(callback, tasks):
                return list(map(callback, tasks))

        local = (21120, 22528)
        fallback = (21248, 22400)
        fourth = (21248, 22528)
        plan = [TASK, local, fallback, fourth]
        with patch("ec2_cfd_archive._prepare_patch", return_value=(input_roofs(), WIND)), \
                patch("ec2_cfd_archive._solve_patch", side_effect=lambda task: (task, None, "local")), \
                patch("ec2_cfd_archive._solve_prepared", side_effect=lambda item: (item[0], None, "fallback")) as solve, \
                patch("ec2_cfd_archive.offload", return_value={TASK: (TASK, None, "remote")}):
            self.assertEqual(_compute_patches(LocalPool(), plan, "bucket", 2, STAMP, 10),
                             [(TASK, None, "remote"), (local, None, "local"), (fallback, None, "fallback"),
                              (fourth, None, "local")])
            self.assertEqual(solve.call_args.args[0][0], fallback)


if __name__ == "__main__":
    unittest.main()
