"""Run the packaged Lambda handler with the native runtime and isolated fake S3."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import resource
import sys
from time import perf_counter
from unittest.mock import patch
from zipfile import ZipFile

from botocore.exceptions import ClientError
import numpy as np

from ec2_cfd_lambda import handler
from ec2_cfd_patch import (SIDE, checksum, job_key, pack_job, pack_result,
                           result_key, solve_patch, unpack_result)

TASK = (21120, 22400)
WIND = (4.0, 2.0, .1)
STAMP = 1795838400
STEPS = 10
BUCKET = "cfd-lambda-smoke"
QUEUE = "arn:aws:sqs:ap-northeast-1:123456789012:cfd-lambda-smoke"
ETAG = "a"*32


def smoke(roof, baseline, forcing):
    body = pack_job(TASK, roof, forcing, STAMP, STEPS)
    digest = sha256(body).digest()
    key = job_key(STAMP, TASK, digest)
    target = result_key(key)
    objects = {}

    class S3:
        def head_object(self, *, Bucket, Key):
            assert (Bucket, Key) == (BUCKET, target)
            if Key not in objects:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")

        def get_object(self, *, Bucket, Key, ChecksumMode, IfMatch):
            assert (Bucket, Key, ChecksumMode, IfMatch) == (BUCKET, key, "ENABLED", f'"{ETAG}"')
            return {"ContentLength": len(body), "Body": BytesIO(body), "ChecksumSHA256": checksum(body)}

        def put_object(self, *, Bucket, Key, Body, ChecksumAlgorithm, ChecksumSHA256, IfNoneMatch):
            assert (Bucket, Key, ChecksumAlgorithm, IfNoneMatch) == (BUCKET, target, "SHA256", "*")
            assert checksum(Body) == ChecksumSHA256 and Key not in objects
            objects[Key] = Body

    event = {"Records": [{"messageId": "ok", "eventSourceARN": QUEUE, "body": json.dumps({
        "Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": key, "eTag": ETAG}}}],
    })}, {"messageId": "wrong-source", "eventSourceARN": "unexpected", "body": "{}"}]}
    with patch.dict("os.environ", {"CFD_SPOOL_BUCKET": BUCKET, "CFD_QUEUE_ARN": QUEUE}), \
            patch("boto3.client", return_value=S3()):
        began = perf_counter()
        first = handler(event, None)
        elapsed = perf_counter() - began
        assert first == {"batchItemFailures": [{"itemIdentifier": "wrong-source"}]}
        assert handler({"Records": event["Records"][:1]}, None) == {"batchItemFailures": []}
    packaged = objects[target]
    origin, wind, diag = unpack_result(packaged, TASK, digest)
    if baseline is None:
        baseline = pack_result(digest, solve_patch(TASK, roof, forcing, STEPS))
    ref_origin, ref_wind, ref_diag = unpack_result(baseline, TASK, digest)
    assert origin == ref_origin
    np.testing.assert_array_equal(wind, ref_wind)
    np.testing.assert_allclose(diag, ref_diag, rtol=1e-7, atol=1e-10)
    valid = wind[wind != -32768]
    assert valid.min() < 0 < valid.max()
    print(json.dumps({"patch": TASK, "max_roof_m": float(roof.max()), "duration_s": round(elapsed, 3),
                      "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2),
                      "vertical_mm_s_min_max": [int(valid.min()), int(valid.max())],
                      "masked_cells": int((wind == -32768).sum()), "divergence_before_after_s_inv": diag,
                      "forcing_m_s": forcing, "slot_utc": STAMP}))


def main():
    if len(sys.argv) == 2:
        # Optional local real-data fixture generated outside Git.
        with ZipFile(Path(sys.argv[1])) as data:
            smoke(np.load(BytesIO(data.read("roof.npy")), allow_pickle=False), data.read("result.bin"),
                  json.loads(data.read("forcing.json")))
    else:
        roof = np.zeros((SIDE, SIDE), dtype="<f4")
        roof[64:128, 40:80] = 40
        roof[88:105, 95:115] = 75
        smoke(roof, None, WIND)


if __name__ == "__main__":
    main()
