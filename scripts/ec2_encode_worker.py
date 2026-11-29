"""Bounded PNG/KTX2 Lambda jobs triggered by private S3 notifications over SQS."""

from base64 import b64decode, b64encode
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import struct
from tempfile import TemporaryDirectory
from urllib.parse import unquote_plus
from zipfile import ZIP_STORED, ZipFile

import numpy as np
import zstandard as zstd

from ec2_encode_lightmap import KTX_MAGIC, PNG_MAGIC, VK_ASTC_6X6_SRGB, encode_tile, known_tile, mip_count
from ec2_format import name_at
from ec2_map_data import MAX_ASSET_BYTES

VERSION = "v1"
SLOT = re.compile(r"[0-9]{8}T[0-9]{2}(?:00|30)00Z")
REQUEST = re.compile(r"v1/jobs/([0-9a-f]{64})/([0-9]{8})-([0-9a-f]{64})\.npz\.zst")
MAX_INPUT = 96 * 1024**2
MAX_BAKE = 192 * 1024**2
MAX_RESULT = 4 * MAX_ASSET_BYTES + 128 * 1024
FORMATS = ("ktx2", "png")
SURFACES = ("building", "ground")
RAW_FILES = {"metadata.npy", *(f"{s}.npy" for s in SURFACES), *(f"{s}_valid.npy" for s in SURFACES)}
OUTPUT_FILES = {"tile.json", *(f"{s}.{fmt}" for s in SURFACES for fmt in FORMATS)}
LOG = logging.getLogger(__name__)


def checksum(payload):
    return b64encode(sha256(payload).digest()).decode()


def result_key(key):
    if REQUEST.fullmatch(key) is None:
        raise ValueError("Invalid encoder object key")
    return key.replace("/jobs/", "/results/", 1).removesuffix(".npz.zst") + ".zip"


@lru_cache(maxsize=1)
def codec_revision():
    directory = Path(__file__).resolve().parent
    return sha256((directory / "ec2_encode_lightmap.py").read_bytes() + Path(__file__).read_bytes()).hexdigest()


def geometry_header(slot, mesh):
    payload = json.dumps({"slot": slot, "mesh": mesh, "codec": codec_revision()},
                         separators=(",", ":"), ensure_ascii=True).encode()
    header = b64encode(payload).decode("ascii")
    if len(header) > 1800:
        raise ValueError("Encoder geometry metadata exceeds the S3 metadata budget")
    return header


def decode_geometry(header, tile):
    if len(header) > 1800:
        raise ValueError("Invalid encoder geometry header")
    request = json.loads(b64decode(header, validate=True))
    if (not SLOT.fullmatch(request["slot"]) or known_tile(request["mesh"])[0] != tile
            or request["codec"] != codec_revision()):
        raise ValueError("Invalid slot or tile in encoder geometry header")
    mesh = request["mesh"]
    for name in SURFACES:
        info = mesh["surfaces"][name]
        w, h, count = (info[key] for key in ("width", "height", "valid_texels"))
        if not all(type(v) is int for v in (w, h, count)) or not (1 <= w <= 4096 and 1 <= h <= 4096 and 1 <= count <= w*h):
            raise ValueError("Invalid encoder atlas dimensions")
    return request["slot"], mesh


def file_map(archive, names, limit):
    files = archive.infolist()
    if (len(files) != len(names) or {member.filename for member in files} != names
            or sum(member.file_size for member in files) > limit or any(member.flag_bits & 1 for member in files)):
        raise ValueError("Invalid encoder archive members")
    return {member.filename: member for member in files}


def decode_bake(blob, path, slot, mesh):
    declared = zstd.frame_content_size(blob)
    if not 0 < declared <= MAX_BAKE:
        raise ValueError("Missing or oversized encoder frame length")
    decompressed = zstd.ZstdDecompressor(max_window_size=131072).decompress(
        blob, max_output_size=MAX_BAKE, allow_extra_data=False)
    if len(decompressed) != declared:
        raise ValueError("Encoder source differs from its declared expanded length")
    with ZipFile(BytesIO(decompressed)) as archive:
        files = file_map(archive, RAW_FILES, MAX_BAKE)
        if files["metadata.npy"].file_size > 65536:
            raise ValueError("Encoder bake metadata exceeds its size limit")
        for name in RAW_FILES:
            with archive.open(name) as member:
                version = np.lib.format.read_magic(member)
                if version != (1, 0):
                    raise ValueError("Unsupported encoder array header")
                shape, _, dtype = np.lib.format.read_array_header_1_0(member)
                if dtype.hasobject or any(dimension > 4096 for dimension in shape):
                    raise ValueError("Invalid encoder array header")
                if member.tell() + int(np.prod(shape, dtype=object)) * dtype.itemsize != files[name].file_size:
                    raise ValueError("Encoder array size differs from header")
    path.write_bytes(decompressed)
    with np.load(path, allow_pickle=False) as data:
        source = json.loads(data["metadata"].item())
        stamp = datetime.fromisoformat(source["slot"])
        if (known_tile(source) != known_tile(mesh) or stamp.utcoffset() is None
                or name_at(stamp.timestamp()) != slot):
            raise ValueError("Bake slot or atlas differs from the encoder request")
        for surface in SURFACES:
            m = mesh["surfaces"][surface]
            w, h = m["width"], m["height"]
            if surface == "ground" and source.get("method") == "precomputed-radiance-transfer":
                w = h = 1024
            chunk, mask = data[surface], data[surface + "_valid"]
            if chunk.shape != (h, w, 3) or chunk.dtype not in (np.dtype("<f2"), np.dtype("<f4")):
                raise ValueError("Invalid encoder radiance array")
            if mask.shape != (h, w) or mask.dtype != np.bool_:
                raise ValueError("Invalid encoder coverage mask")
    return source


def result_archive(tile, rows, metadata):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_STORED) as archive:
        archive.writestr("tile.json", metadata)
        for row_tile, _, surface, fmt, body, _ in rows:
            if row_tile != tile:
                raise ValueError("Wrong tile in encoder result")
            archive.writestr(f"{surface}.{fmt}", body)
    payload = output.getvalue()
    if len(payload) > MAX_RESULT:
        raise ValueError("Encoder result exceeds its size limit")
    return payload


def decode_result(blob, tile, atlas, slot, mesh, source):
    if len(blob) > MAX_RESULT:
        raise ValueError("Encoded tile exceeds its size limit")
    with ZipFile(BytesIO(blob)) as archive:
        files = file_map(archive, OUTPUT_FILES, MAX_RESULT)
        if not 0 < files["tile.json"].file_size <= 65536:
            raise ValueError("Wrong encoded tile metadata size")
        metadata = json.loads(archive.read("tile.json"))
        if known_tile(metadata) != (tile, atlas) or set(metadata["surfaces"]) != set(SURFACES):
            raise ValueError("Incorrect encoded tile identity")
        metadata["method"] = source.get("method", "diffuse-path-tracing")
        rows = []
        for surface in SURFACES:
            base = mesh["surfaces"][surface]
            encoded = metadata["surfaces"][surface]
            original = (1024, 1024) if surface == "ground" and metadata["method"] == "precomputed-radiance-transfer" else (
                base["width"], base["height"])
            variants = encoded["textures"]
            if set(variants) != set(FORMATS) or (encoded["width"], encoded["height"]) != original:
                raise ValueError("Encoded tile is incomplete or has wrong dimensions")
            for fmt in FORMATS:
                key = f"{surface}.{fmt}"
                if not 0 < files[key].file_size <= MAX_ASSET_BYTES:
                    raise ValueError("Encoded texture exceeds delivery size")
                body = archive.read(key)
                item = variants[fmt]
                w, h = item["width"], item["height"]
                tag = sha256(bytes.fromhex(atlas) + body).hexdigest()
                expected = f"/v1/lighting/texture?slot={slot}&tile={tile}&surface={surface}&format={fmt}&revision={tag}"
                if (type(w) is not int or type(h) is not int or not (0 < w <= original[0] and 0 < h <= original[1])
                        or item["etag"] != tag or item["path"] != expected or item["bytes"] != len(body)
                        or surface == "ground" and metadata["method"] == "precomputed-radiance-transfer"
                        and (w, h) != original):
                    raise ValueError("Encoded texture metadata does not match the resulting texture")
                if fmt == "png":
                    if not body.startswith(PNG_MAGIC) or struct.unpack_from(">II", body, 16) != (w, h):
                        raise ValueError("Encoded PNG header does not match")
                else:
                    if not body.startswith(KTX_MAGIC):
                        raise ValueError("Encoded KTX2 signature does not match")
                    vk, _, width, height, _, _, _, levels, compression = struct.unpack_from("<9I", body, 12)
                    if (vk, width, height, levels, compression) != (VK_ASTC_6X6_SRGB, w, h, mip_count(w, h), 2):
                        raise ValueError("Encoded KTX2 header does not match")
                rows.append((tile, atlas, surface, fmt, body, tag))
            if "mesh" in base:
                encoded["mesh"] = base["mesh"]
    return tile, rows, json.dumps(metadata)


def get_checked(client, bucket, key, limit, etag=None):
    if etag is not None:
        if not re.fullmatch(r"[0-9a-f]{32}(?:-[0-9]+)?", etag):
            raise ValueError("Invalid source object ETag")
    options = {"IfMatch": f'"{etag}"'} if etag else {}
    response = client.get_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED", **options)
    with closing(response["Body"]) as stream:
        n = response["ContentLength"]
        if type(n) is not int or not 0 < n <= limit:
            raise ValueError("Encoder object exceeds size limit")
        blob = stream.read(n + 1)
    if len(blob) != n or checksum(blob) != response.get("ChecksumSHA256"):
        raise ValueError("Encoder S3 object checksum mismatch")
    return blob, response.get("Metadata", {})


def process_record(client, bucket, record, encoder):
    from botocore.exceptions import ClientError

    s3 = record["s3"]
    key = unquote_plus(s3["object"]["key"], errors="strict")
    if s3["bucket"]["name"] != bucket or REQUEST.fullmatch(key) is None:
        raise ValueError("Unexpected texture encoder event")
    _, tile, digest = REQUEST.fullmatch(key).groups()
    target = result_key(key)
    try:
        client.head_object(Bucket=bucket, Key=target)
        return
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] not in (403, 404):
            raise
    blob, source_metadata = get_checked(client, bucket, key, MAX_INPUT, s3["object"]["eTag"])
    slot, mesh = decode_geometry(source_metadata["geometry"], tile)
    if job_digest(blob, source_metadata["geometry"]) != digest:
        raise ValueError("Encoder job differs from its content-addressed key")
    with TemporaryDirectory() as directory:
        bake = Path(directory) / "tile.npz"
        source = decode_bake(blob, bake, slot, mesh)
        result = result_archive(*encode_tile(slot, tile, bake, source, mesh, encoder, 2))
        decode_result(result, tile, mesh["atlas"], slot, mesh, source)
    try:
        client.put_object(Bucket=bucket, Key=target, Body=result, IfNoneMatch="*",
                          ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum(result))
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise


def job_digest(blob, header):
    digest = sha256(header.encode("ascii") + b"\0")
    digest.update(blob)
    return digest.hexdigest()


def handler(event, _context):
    import boto3
    from botocore.config import Config

    bucket, source = os.environ["ENCODER_BUCKET"], os.environ["ENCODER_QUEUE_ARN"]
    client = boto3.client("s3", config=Config(connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 3}))
    failed = []
    for message in event["Records"]:
        try:
            if message["eventSourceARN"] != source:
                raise ValueError("Unexpected texture encoder queue")
            body = json.loads(message["body"])
            if body.get("Event") == "s3:TestEvent" and body.get("Bucket") == bucket:
                continue
            for record in body["Records"]:
                process_record(client, bucket, record, "/var/task/ktx/bin/ktx")
        except Exception:
            LOG.exception("Tile encode failed")
            failed.append({"itemIdentifier": message["messageId"]})
    return {"batchItemFailures": failed}
