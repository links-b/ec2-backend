"""Rank verified landmarks through the private Lambda relay."""

from functools import lru_cache
import json
import logging
import os

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

LOG = logging.getLogger("regional-api")


@lru_cache(maxsize=1)
def runtime():
    return boto3.client("lambda", region_name="ap-northeast-1", config=Config(
        connect_timeout=.6, read_timeout=5, retries={"total_max_attempts": 1, "mode": "standard"},
    ))


def rank_landmarks(candidates):
    """Return a verified ordering of candidate indexes, or None for local ranking."""
    function = os.environ.get("TOKYO_WALK_BEDROCK_RELAY_ARN")
    if len(candidates) < 2 or not function or os.environ.get("TOKYO_WALK_BEDROCK_ENABLED") != "1":
        return None
    # Quantization and ordinal IDs keep both origin and landmark coordinates out of inference.
    payload = [{"id": index, "name": item["name"][:100], "category": item["category"][:60],
                "distance_from_target_m": round(item["distance_delta_m"] / 50) * 50}
               for index, item in enumerate(candidates)]
    try:
        result = runtime().invoke(
            FunctionName=function, InvocationType="RequestResponse", Payload=json.dumps(payload).encode(),
        )
        with result["Payload"] as body:
            if result.get("FunctionError"):
                raise ValueError("ranking relay failed")
            response = body.read(257)
        if len(response) > 256:
            raise ValueError("oversized ranking output")
        ids = json.loads(response)
        if (type(ids) is not list or len(ids) != len(candidates)
                or any(type(value) is not int for value in ids) or set(ids) != set(range(len(candidates)))):
            raise ValueError("invalid ranking IDs")
        return ids
    except (BotoCoreError, ClientError, KeyError, TypeError, ValueError):
        LOG.warning("Landmark ranking unavailable; selected locally")
        return None
