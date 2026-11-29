"""Consume private, checksummed nested CFD jobs triggered by S3 over SQS."""

from contextlib import closing
import json
import logging
import os
import re
from urllib.parse import unquote_plus

from ec2_cfd_patch import KEY, JOB_BYTES, checksum, pack_result, result_key, solve_patch, unpack_job

LOG = logging.getLogger(__name__)
_CLIENT = None


def http_status(error):
    return error.response["ResponseMetadata"]["HTTPStatusCode"]


def process(client, bucket, event):
    from botocore.exceptions import ClientError

    source = event["s3"]
    key = unquote_plus(source["object"]["key"], errors="strict")
    tag = source["object"]["eTag"]
    if (source["bucket"]["name"] != bucket or not KEY.fullmatch(key)
            or not re.fullmatch(r"[0-9a-f]{32}", tag)):
        raise ValueError("unexpected CFD S3 event")
    target = result_key(key)
    try:
        client.head_object(Bucket=bucket, Key=target)
        return
    except ClientError as error:
        if http_status(error) not in (403, 404):
            raise
    response = client.get_object(Bucket=bucket, Key=key, IfMatch=f'"{tag}"', ChecksumMode="ENABLED")
    with closing(response["Body"]) as stream:
        if response["ContentLength"] != JOB_BYTES:
            raise ValueError("unexpected CFD job size")
        body = stream.read(JOB_BYTES + 1)
    if checksum(body) != response.get("ChecksumSHA256"):
        raise ValueError("CFD job checksum mismatch")
    task, roofs, wind, steps, digest = unpack_job(body, key)
    result = pack_result(digest, solve_patch(task, roofs, wind, steps))
    try:
        client.put_object(Bucket=bucket, Key=target, Body=result, IfNoneMatch="*",
                          ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum(result))
    except ClientError as error:
        if http_status(error) != 412:
            raise


def handler(event, _context):
    global _CLIENT
    if _CLIENT is None:
        import boto3
        from botocore.config import Config

        _CLIENT = boto3.client("s3", config=Config(connect_timeout=3, read_timeout=10,
                                                   retries={"total_max_attempts": 2}))
    bucket, queue = os.environ["CFD_SPOOL_BUCKET"], os.environ["CFD_QUEUE_ARN"]
    failed = []
    for message in event["Records"]:
        try:
            if message["eventSourceARN"] != queue:
                raise ValueError("unexpected CFD queue")
            body = json.loads(message["body"])
            if body.get("Event") == "s3:TestEvent" and body.get("Bucket") == bucket:
                continue
            for record in body["Records"]:
                process(_CLIENT, bucket, record)
        except Exception as exc:
            LOG.warning("CFD patch failed (%s)", type(exc).__name__)
            failed.append({"itemIdentifier": message["messageId"]})
    return {"batchItemFailures": failed}
