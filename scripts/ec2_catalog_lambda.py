"""Serve small, read-only product catalogs on the existing ALB mTLS listener."""

from base64 import b64encode
from contextlib import closing
from hashlib import sha256
from http import HTTPStatus
import json
import logging
import os
import re
import time
from urllib.parse import unquote_plus

from ec2_grid import grid_metadata
from ec2_map_data import SHA256, MapDataError, encode_json, overlaps, parse_bbox, response
from ec2_request_identity import LEAF_HEADER, leaf_fingerprint

ROUTES = frozenset(("/v1/grid", "/v1/osm/tiles", "/v1/plateau/tiles"))
DEFAULT_KEY = "catalogs/v1/current.json"
MAX_CATALOG_BYTES = 2 * 1024**2
MAX_RESPONSE_BYTES = 950_000
MAX_TARGET = 768
CATALOG_CACHE_S = 30
LOG = logging.getLogger("catalog-api")
_catalog = None
_client = None


def read_catalog():
    global _client, _catalog
    key = os.environ.get("CATALOG_KEY", DEFAULT_KEY)
    bucket = os.environ["CATALOG_BUCKET"]
    now = time.monotonic()
    if _catalog is not None and _catalog[:2] == (bucket, key) and now < _catalog[2]:
        return _catalog[3]
    try:
        if _client is None:
            import boto3
            _client = boto3.client("s3")
        source = _client.get_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        with closing(source["Body"]) as body:
            size = source["ContentLength"]
            if type(size) is not int or not 0 < size <= MAX_CATALOG_BYTES:
                raise ValueError("Unexpected catalog size")
            payload = body.read(size + 1)
            if len(payload) != size or b64encode(sha256(payload).digest()).decode() != source.get("ChecksumSHA256"):
                raise ValueError("Incomplete catalog")
    except Exception as exc:
        # Only the managed SDK and the bounded S3 read are in this failure boundary.
        LOG.warning("catalog S3 read failed")
        raise MapDataError(503, "map_data_unavailable") from exc
    data = json.loads(payload)
    if (data["schema"] != 1 or not SHA256.fullmatch(data["map_manifest_sha256"])
            or not isinstance(data["plateau"]["tiles"], list) or len(data["plateau"]["tiles"]) > 4096
            or not isinstance(data["osm"], dict)):
        raise ValueError("Invalid catalog envelope")
    _catalog = (bucket, key, now + CATALOG_CACHE_S, data)
    return data


def trusted_target(event):
    try:
        arn = event["requestContext"]["elb"]["targetGroupArn"]
        account = os.environ["ALB_ACCOUNT_ID"]
        region = os.environ["AWS_REGION"]
        group = os.environ["ALB_TARGET_GROUP_NAME"]
        prefix = f"arn:aws:elasticloadbalancing:{region}:{account}:targetgroup/{group}/"
        return re.fullmatch(re.escape(prefix) + r"[0-9a-f]{16}", arn) is not None
    except (KeyError, TypeError):
        return False


def event_headers(event):
    values = {}
    for key, items in (event.get("multiValueHeaders") or {}).items():
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
            raise MapDataError(400, "invalid_headers")
        values.setdefault(key.lower(), []).extend(items)
    return values


def query_fields(event, path, accepted):
    fields = {}
    size = len(path)
    pairs = event.get("multiValueQueryStringParameters") or {}
    if event.get("queryStringParameters") or not isinstance(pairs, dict) or len(pairs) > len(accepted):
        raise MapDataError(400, "invalid_map_query")
    for escaped_name, values in pairs.items():
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
            raise MapDataError(400, "invalid_map_query")
        size += len(escaped_name) + len(values[0]) + 2
        if size > MAX_TARGET:
            raise MapDataError(414, "request_target_too_long")
        try:
            name = unquote_plus(escaped_name, errors="strict")
            value = unquote_plus(values[0], errors="strict")
        except UnicodeError as exc:
            raise MapDataError(400, "invalid_map_query") from exc
        if name not in accepted or name in fields or not value:
            raise MapDataError(400, "invalid_map_query")
        fields[name] = value
    return fields


def result(status, payload, headers=(), content_type="application/json"):
    values = {"Content-Type": [content_type], "X-Content-Type-Options": ["nosniff"]}
    for name, value in headers:
        values[name] = [value]
    values.setdefault("Cache-Control", ["private, no-store"])
    if status == 503:
        values["Retry-After"] = ["1"]
    return {"statusCode": status, "statusDescription": f"{status} {HTTPStatus(status).phrase}",
            "isBase64Encoded": False, "multiValueHeaders": values, "body": payload.decode("utf-8")}


def process(event):
    if not trusted_target(event):
        raise MapDataError(403, "trusted_listener_required")
    path = event.get("path")
    if event.get("httpMethod") != "GET" or path not in ROUTES:
        raise MapDataError(404, "unknown_route")
    headers = event_headers(event)
    if event.get("body") or headers.get("transfer-encoding") or headers.get("content-length", ["0"]) != ["0"]:
        raise MapDataError(400, "request_body_not_supported")
    try:
        leaf_fingerprint(headers.get(LEAF_HEADER.lower(), []))
    except ValueError as exc:
        raise MapDataError(403, str(exc)) from exc
    if path == "/v1/grid":
        if event.get("queryStringParameters") or event.get("multiValueQueryStringParameters"):
            raise MapDataError(400, "unexpected_query")
        return result(200, json.dumps(grid_metadata()).encode())
    fields = query_fields(event, path, {"bbox"} if path == "/v1/plateau/tiles" else set())
    bbox = parse_bbox(fields["bbox"]) if "bbox" in fields else None
    data = read_catalog()["plateau" if path == "/v1/plateau/tiles" else "osm"]
    if bbox is not None:
        data = {**data, "tiles": [tile for tile in data["tiles"] if overlaps(bbox, tile["bounds"])]}
    conditional = {"If-None-Match": ",".join(headers.get("if-none-match", ()))}
    status, payload, kind, outgoing = response(encode_json(data), "application/json", conditional, 300)
    return result(status, payload, outgoing, kind)


def handler(event, _context):
    try:
        reply = process(event)
        if len(json.dumps(reply, ensure_ascii=True, separators=(",", ":")).encode()) > MAX_RESPONSE_BYTES:
            raise MapDataError(503, "map_catalog_too_large")
        return reply
    except MapDataError as error:
        return result(error.status, encode_json({"error": error.code}))
    except (AttributeError, KeyError, TypeError, ValueError):
        return result(503, b'{"error":"map_data_unavailable"}')
