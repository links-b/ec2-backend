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

from ec2_catalog_assets import PlateauAssets
from ec2_format import INTERVAL, SLOT_COUNT, SLOT_PATTERN, current_slot, time_of
from ec2_location_search import PATH as SEARCH_PATH, search as search_places
from ec2_grid import grid_metadata
from ec2_map_data import SHA256, MapDataError, encode_json, overlaps, parse_bbox, response
from ec2_request_identity import LEAF_HEADER, leaf_fingerprint
from ec2_snapshot_catalog import KEY as SNAPSHOT_KEY, listing

MAP_ROUTES = frozenset(("/v1/grid", "/v1/osm/tiles", "/v1/plateau/tiles"))
SNAPSHOT_ROUTES = frozenset(("/v1/snapshots", "/v1/snapshot"))
ASSET_ROUTES = frozenset(("/v1/plateau/buildings", "/v1/plateau/mesh"))
ROUTES = MAP_ROUTES | SNAPSHOT_ROUTES | ASSET_ROUTES | {SEARCH_PATH}
DEFAULT_KEY = "catalogs/v1/current.json"
MAX_CATALOG_BYTES = 2 * 1024**2
MAX_RESPONSE_BYTES = 950_000
MAX_TARGET = 768
CATALOG_CACHE_S = 30
LOG = logging.getLogger("regional-catalog")
_catalog = None
_client = None
_assets = None


def s3_client():
    global _client
    if _client is None:
        import boto3
        from botocore.config import Config
        _client = boto3.client("s3", config=Config(connect_timeout=1, read_timeout=2,
                                                  retries={"total_max_attempts": 1}))
    return _client


def read_object(key):
    bucket = os.environ["CATALOG_BUCKET"]
    try:
        source = s3_client().get_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        with closing(source["Body"]) as body:
            size = source["ContentLength"]
            if type(size) is not int or not 0 < size <= MAX_CATALOG_BYTES:
                raise ValueError("Unexpected catalog size")
            payload = body.read(size + 1)
            if len(payload) != size or b64encode(sha256(payload).digest()).decode() != source.get("ChecksumSHA256"):
                raise ValueError("Incomplete catalog")
    except Exception as exc:
        LOG.warning("catalog S3 read failed")
        raise MapDataError(503, "catalog_unavailable") from exc
    return json.loads(payload)


def read_catalog():
    global _catalog
    key = os.environ.get("CATALOG_KEY", DEFAULT_KEY)
    bucket = os.environ["CATALOG_BUCKET"]
    now = time.monotonic()
    if _catalog is not None and _catalog[:2] == (bucket, key) and now < _catalog[2]:
        return _catalog[3]
    try:
        data = read_object(key)
    except MapDataError as exc:
        raise MapDataError(503, "map_data_unavailable") from exc
    if (data["schema"] != 1 or not SHA256.fullmatch(data["map_manifest_sha256"])
            or not isinstance(data["plateau"]["tiles"], list) or len(data["plateau"]["tiles"]) > 4096
            or not isinstance(data["osm"], dict)):
        raise ValueError("Invalid catalog envelope")
    _catalog = (bucket, key, now + CATALOG_CACHE_S, data)
    return data


_snapshot = None


def read_snapshots():
    global _snapshot
    bucket = os.environ["CATALOG_BUCKET"]
    now = time.monotonic()
    if _snapshot is not None and _snapshot[0] == bucket and now < _snapshot[1]:
        return _snapshot[2]
    try:
        data = read_object(SNAPSHOT_KEY)
        slots = data["slots"]
        times = [time_of(slot) for slot in slots]
        if (data["schema"] != 1 or len(times) != SLOT_COUNT
                or times[0] > current_slot() or times[0] < current_slot() - 2 * INTERVAL
                or times[0] % INTERVAL or any(new - old != INTERVAL for new, old in zip(times, times[1:]))
                or any(not isinstance(item, dict) or item.get("slot_utc") != slot for slot, item in slots.items())):
            raise ValueError("Invalid snapshot catalog")
    except (KeyError, TypeError, ValueError, MapDataError) as exc:
        raise MapDataError(503, "snapshot_catalog_unavailable") from exc
    _snapshot = (bucket, now + 3, slots)
    return slots


def snapshot_result(event, path):
    if path == "/v1/snapshots":
        if event.get("queryStringParameters") or event.get("multiValueQueryStringParameters"):
            raise MapDataError(400, "unexpected_query")
        return result(200, json.dumps(listing(list(read_snapshots()))).encode())
    try:
        slot = query_fields(event, path, {"slot"})["slot"]
        if not SLOT_PATTERN.fullmatch(slot) or time_of(slot) % INTERVAL:
            raise ValueError("Invalid slot")
    except (KeyError, ValueError, MapDataError) as exc:
        if isinstance(exc, MapDataError) and exc.status == 414:
            raise
        raise MapDataError(400, "invalid_snapshot") from exc
    try:
        return result(200, json.dumps(read_snapshots()[slot]).encode())
    except KeyError as exc:
        raise MapDataError(404, "snapshot_unavailable") from exc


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


def result(status, payload, headers=(), content_type="application/json", *, binary=False):
    values = {"Content-Type": [content_type], "X-Content-Type-Options": ["nosniff"]}
    for name, value in headers:
        values[name] = [value]
    values.setdefault("Cache-Control", ["private, no-store"])
    if status == 503:
        values["Retry-After"] = ["1"]
    return {"statusCode": status, "statusDescription": f"{status} {HTTPStatus(status).phrase}",
            "isBase64Encoded": binary, "multiValueHeaders": values,
            "body": b64encode(payload).decode("ascii") if binary else payload.decode("utf-8")}


def asset_result(event, path, headers):
    global _assets
    accepted = {"tile"} if path == "/v1/plateau/buildings" else {"tile", "lod", "format"}
    fields = query_fields(event, path, accepted)
    if (not re.fullmatch(r"[0-9]{8}", fields.get("tile", ""))
            or path == "/v1/plateau/mesh" and (
                fields.get("lod") != "overview" or fields.get("format", "usdz") != "usdz")):
        raise MapDataError(400, "invalid_plateau_tile")
    catalog = read_catalog()
    revision = catalog["map_manifest_sha256"]
    bucket = os.environ["CATALOG_BUCKET"]
    if _assets is None or _assets.bucket != bucket:
        _assets = PlateauAssets(s3_client(), bucket)
    request = {"If-None-Match": ",".join(headers.get("if-none-match", ()))}
    status, payload, kind, outgoing = _assets.serve(path, fields, revision, request, mesh_format=catalog.get("plateau", {}).get("mesh_format"))
    return result(status, payload, outgoing, kind, binary=status == 200)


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
    if path == SEARCH_PATH:
        fields = query_fields(event, path, {"q", "lat", "lon", "limit"})
        return result(200, encode_json(search_places(fields)), content_type="application/geo+json")
    if path in ASSET_ROUTES:
        return asset_result(event, path, headers)
    if path in SNAPSHOT_ROUTES:
        return snapshot_result(event, path)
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
