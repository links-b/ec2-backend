"""Exercise the production worker with the actual KTX binary in the Lambda runtime."""

import json
from io import BytesIO
from pathlib import Path
import sys
from unittest.mock import patch

from botocore.exceptions import ClientError
import numpy as np
import zstandard as zstd

from ec2_encode_worker import checksum, decode_result, geometry_header, handler, job_digest, result_key

SLOT = "20261128T040000Z"
TILE = "53394611"
BUCKET = "encoder-smoke"
QUEUE = "arn:aws:sqs:ap-northeast-1:123456789012:encoder-smoke"
ETAG = "a" * 32


def smoke():
    atlas = "b" * 64
    mesh = {
        "tile": TILE, "atlas": atlas, "surfaces": {
            "building": {"width": 64, "height": 48, "valid_texels": 64 * 48},
            "ground": {"width": 256, "height": 256, "valid_texels": 256 * 256},
        },
    }
    if len(sys.argv) > 1:
        blob = Path(sys.argv[1]).read_bytes()
        mesh = json.loads(Path(sys.argv[2]).read_text())
        with np.load(BytesIO(blob), allow_pickle=False) as bake:
            source = json.loads(bake["metadata"].item())
    else:
        source = {
            "tile": TILE, "atlas": atlas, "slot": "2026-11-28T04:00:00+00:00",
            "method": "precomputed-radiance-transfer", "ground_update_edge": 1024, "context_m": 1500, "weather": {},
            "samples_per_texel": 64, "maximum_diffuse_bounces": 0,
        }
        building = np.ones((48, 64, 3), dtype=np.float16)
        ramp = np.arange(1024, dtype=np.float32)
        od = (ramp[:, None] + ramp[None, :]) % 63 / 64
        ground = np.repeat(od[:, :, None], 3, axis=2).astype(np.float16)
        uncompressed = BytesIO()
        np.savez(uncompressed, metadata=json.dumps(source), building=building, ground=ground,
                 building_valid=np.ones(building.shape[:2], dtype=bool),
                 ground_valid=np.ones(ground.shape[:2], dtype=bool))
        blob = uncompressed.getvalue()

    compressed = zstd.ZstdCompressor(level=1).compress(blob)
    header = geometry_header(SLOT, mesh)
    key = f"v1/jobs/{'c'*64}/{TILE}-{job_digest(compressed, header)}.npz.zst"
    result = result_key(key)
    event = {"Records": [{"messageId": "ready", "eventSourceARN": QUEUE, "body": json.dumps({"Records": [
        {"s3": {"bucket": {"name": BUCKET}, "object": {"key": key, "eTag": ETAG}}},
    ]})}, {"messageId": "invalid", "eventSourceARN": QUEUE, "body": "{}"}]}
    objects = {}

    class S3:
        def head_object(self, *, Bucket, Key):
            assert (Bucket, Key) == (BUCKET, result)
            if Key not in objects:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")

        def get_object(self, *, Bucket, Key, ChecksumMode, IfMatch):
            assert (Bucket, Key, ChecksumMode, IfMatch) == (BUCKET, key, "ENABLED", f'"{ETAG}"')
            return {"ContentLength": len(compressed), "Body": BytesIO(compressed),
                    "ChecksumSHA256": checksum(compressed), "Metadata": {"geometry": header}}

        def put_object(self, *, Bucket, Key, Body, ChecksumAlgorithm, ChecksumSHA256, IfNoneMatch):
            assert (Bucket, Key, ChecksumAlgorithm, IfNoneMatch) == (BUCKET, result, "SHA256", "*")
            assert checksum(Body) == ChecksumSHA256
            assert Key not in objects
            objects[Key] = Body

    with patch.dict("os.environ", {"ENCODER_BUCKET": BUCKET, "ENCODER_QUEUE_ARN": QUEUE}), \
            patch("boto3.client", return_value=S3()):
        assert handler(event, None) == {"batchItemFailures": [{"itemIdentifier": "invalid"}]}
        event["Records"].pop()
        assert handler(event, None) == {"batchItemFailures": []}
    _, rows, metadata = decode_result(objects[result], TILE, mesh["atlas"], SLOT, mesh, source)
    assert len(rows) == 4
    print(f"geometry header {len(header)} bytes, job {len(compressed)} bytes")
    print({fmt: [data["width"], data["height"], data["bytes"]]
           for fmt, data in json.loads(metadata)["surfaces"]["ground"]["textures"].items()})


if __name__ == "__main__":
    smoke()
