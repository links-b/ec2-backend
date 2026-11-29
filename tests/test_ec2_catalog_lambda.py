from base64 import b64encode
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

import ec2_catalog_lambda as api
from ec2_format import INTERVAL, SLOT_COUNT, name_at
from ec2_grid import grid_metadata
from ec2_map_data import MapData, encode_json
from ec2_request_identity import LEAF_HEADER
from ec2_snapshot_catalog import listing, provenance


ACCOUNT = "123456789012"
TARGET = "tokyo-regional-catalog"
ARN = f"arn:aws:elasticloadbalancing:ap-northeast-1:{ACCOUNT}:targetgroup/{TARGET}/1234567890abcdef"
CERTIFICATE = quote("-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----")


class CatalogLambdaTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "ALB_ACCOUNT_ID": ACCOUNT, "AWS_REGION": "ap-northeast-1", "ALB_TARGET_GROUP_NAME": TARGET,
            "CATALOG_BUCKET": "readonly-service-catalog",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("_catalog", "_snapshot"):
            cache = patch.object(api, name, None)
            cache.start()
            self.addCleanup(cache.stop)

    def event(self, path, **kwargs):
        return {
            "requestContext": {"elb": {"targetGroupArn": ARN}}, "httpMethod": "GET", "path": path,
            "multiValueHeaders": {LEAF_HEADER.lower(): [CERTIFICATE]}, **kwargs,
        }

    def test_grid_matches_the_shared_ec2_wire_shape_without_s3(self):
        with patch.object(api, "read_catalog") as source:
            reply = api.handler(self.event("/v1/grid"), None)
            source.assert_not_called()
        self.assertEqual(reply["statusCode"], 200)
        self.assertEqual(json.loads(reply["body"]), grid_metadata())
        self.assertEqual(reply["multiValueHeaders"]["Cache-Control"], ["private, no-store"])

    def test_listener_and_single_verified_client_header_required(self):
        for event in (self.event("/v1/grid", requestContext={}), self.event("/v1/grid", multiValueHeaders={}),
                      self.event("/v1/grid", multiValueHeaders={
                          LEAF_HEADER: [CERTIFICATE], LEAF_HEADER.lower(): [CERTIFICATE],
                      })):
            self.assertEqual(api.handler(event, None)["statusCode"], 403)

    def test_non_catalog_paths_and_request_bodies_are_rejected(self):
        self.assertEqual(api.handler(self.event("/v1/region"), None)["statusCode"], 404)
        self.assertEqual(api.handler(self.event("/v1/grid", httpMethod="POST"), None)["statusCode"], 404)
        self.assertEqual(api.handler(self.event("/v1/grid", body="unexpected"), None)["statusCode"], 400)

    def test_bbox_body_etag_and_conditional_response_match_disk_catalog(self):
        original = {"tiles": [
            {"id": "53394611", "bounds": [139.76, 35.68, 139.77, 35.69]},
            {"id": "53394612", "bounds": [139.77, 35.68, 139.78, 35.69]},
            {"id": "53397200", "bounds": [139.90, 35.80, 139.91, 35.81]},
        ]}
        bbox = "139.765,35.685,139.775,35.695"
        route = "/v1/plateau/tiles"
        event = self.event(route, multiValueQueryStringParameters={"bbox": [quote(bbox)]})
        with TemporaryDirectory() as work:
            root = Path(work)
            (root / "plateau").mkdir()
            (root / "plateau/catalog.json").write_bytes(encode_json(original))
            _, expected_body, _, expected_headers = MapData(root).handle(route, f"bbox={bbox}", {}, lambda _: None)
        with patch.object(api, "read_catalog", return_value={"plateau": original}):
            reply = api.handler(event, None)
            self.assertEqual(reply["statusCode"], 200)
            self.assertEqual(reply["body"].encode(), expected_body)
            self.assertEqual([tile["id"] for tile in json.loads(reply["body"])["tiles"]],
                             ["53394611", "53394612"])
            etag = dict(expected_headers)["ETag"]
            self.assertEqual(reply["multiValueHeaders"]["ETag"], [etag])
            event["multiValueHeaders"]["if-none-match"] = [etag]
            reply = api.handler(event, None)
        self.assertEqual((reply["statusCode"], reply["body"]), (304, ""))

    def test_duplicate_and_malformed_bbox_fail_before_s3(self):
        with patch.object(api, "read_catalog") as source:
            for values in (["1,2,3,4", "2,3,4,5"], ["%FF"], ["nan,0,180,90"]):
                event = self.event("/v1/plateau/tiles", multiValueQueryStringParameters={"bbox": values})
                self.assertEqual(api.handler(event, None)["statusCode"], 400)
            source.assert_not_called()

    def test_catalog_is_read_once_and_checked_against_s3_sha256(self):
        contents = encode_json({"schema": 1, "map_manifest_sha256": "a" * 64, "plateau": {"tiles": []}, "osm": {}})
        client = Mock()
        client.get_object.return_value = {"Body": BytesIO(contents), "ContentLength": len(contents),
                                          "ChecksumSHA256": b64encode(sha256(contents).digest()).decode()}
        with patch.object(api, "_client", client):
            for _ in range(2):
                self.assertEqual(api.handler(self.event("/v1/osm/tiles"), None)["statusCode"], 200)
        client.get_object.assert_called_once_with(Bucket="readonly-service-catalog",
                                                  Key="catalogs/v1/current.json", ChecksumMode="ENABLED")

    def test_oversized_event_response_is_a_bounded_retryable_error(self):
        with patch.object(api, "read_catalog", return_value={"osm": {"fill": "a" * api.MAX_RESPONSE_BYTES}}):
            reply = api.handler(self.event("/v1/osm/tiles"), None)
        self.assertEqual(reply["statusCode"], 503)
        self.assertEqual(reply["multiValueHeaders"]["Retry-After"], ["1"])
        self.assertLess(len(json.dumps(reply)), 1024)


    def test_snapshot_window_and_detail_have_the_shared_wire_shape(self):
        now = 1_800_000_000
        slots = [name_at(now - index * INTERVAL) for index in range(SLOT_COUNT)]
        items = {slot: provenance(slot, {"source": "forecast", "satellite_cloud": True}) for slot in slots}
        with patch.object(api, "read_object", return_value={"schema": 1, "slots": items}) as source:
            with patch.object(api, "current_slot", return_value=now):
                reply = api.handler(self.event("/v1/snapshots"), None)
                self.assertEqual(reply["statusCode"], 200)
                self.assertEqual(json.loads(reply["body"]), listing(slots))
                detail = self.event("/v1/snapshot", multiValueQueryStringParameters={"slot": slots[:1]})
                self.assertEqual(json.loads(api.handler(detail, None)["body"]), items[slots[0]])
                detail["multiValueQueryStringParameters"]["slot"] = [name_at(now + INTERVAL)]
                self.assertEqual(api.handler(detail, None)["statusCode"], 404)
            source.assert_called_once_with(api.SNAPSHOT_KEY)

    def test_snapshot_query_validated_before_object_access(self):
        with patch.object(api, "read_object") as source:
            event = self.event("/v1/snapshot", multiValueQueryStringParameters={"slot": ["wrong"]})
            self.assertEqual(api.handler(event, None)["statusCode"], 400)
            event["multiValueQueryStringParameters"]["slot"] = ["20261128T120000Z"] * 2
            self.assertEqual(api.handler(event, None)["statusCode"], 400)
            source.assert_not_called()

    def test_partial_or_stale_snapshot_catalog_cannot_be_served(self):
        now = 1_800_000_000
        old = [name_at(now - (index + 3) * INTERVAL) for index in range(SLOT_COUNT)]
        items = {slot: provenance(slot, {}) for slot in old}
        with patch.object(api, "current_slot", return_value=now):
            for incomplete in (items, dict(list(items.items())[:-1]), []):
                with patch.object(api, "read_object", return_value={"schema": 1, "slots": incomplete}):
                    self.assertEqual(api.handler(self.event("/v1/snapshots"), None)["statusCode"], 503)

    def test_asset_gzip_preserves_bytes_etag_and_empty_conditional(self):
        from base64 import b64decode
        from gzip import compress

        packed = compress(b'{"type":"FeatureCollection","features":[]}')
        source = Mock(bucket="readonly-service-catalog")
        tag = '"' + sha256(packed).hexdigest() + '"'
        mime = "application/geo+json"
        source.serve.side_effect = [
            (200, packed, mime, [("ETag", tag), ("Content-Encoding", "gzip")]),
            (304, b"", mime, [("ETag", tag)]),
        ]
        path = "/v1/plateau/buildings"
        query = {"tile": ["53394611"]}
        with patch.object(api, "_assets", source), patch.object(api, "read_catalog",
                                                                return_value={"map_manifest_sha256": "a" * 64}):
            event = self.event(path, multiValueQueryStringParameters=query)
            reply = api.handler(event, None)
            self.assertEqual(reply["statusCode"], 200)
            self.assertTrue(reply["isBase64Encoded"])
            self.assertEqual(b64decode(reply["body"]), packed)
            self.assertEqual(reply["multiValueHeaders"]["ETag"], [tag])
            event["multiValueHeaders"]["if-none-match"] = [tag]
            reply = api.handler(event, None)
            self.assertEqual((reply["statusCode"], reply["isBase64Encoded"], reply["body"]), (304, False, ""))
        self.assertEqual(source.serve.call_args.args[-1], {"If-None-Match": tag})

    def test_excludes_full_mesh_and_invalid_tile_before_catalog_read(self):
        with patch.object(api, "read_catalog") as catalog:
            for path, fields in (
                ("/v1/plateau/mesh", {"tile": ["53394611"]}),
                ("/v1/plateau/mesh", {"tile": ["53394611"], "lod": ["full"]}),
                ("/v1/plateau/buildings", {"tile": ["../wrong"]}),
            ):
                event = self.event(path, multiValueQueryStringParameters=fields)
                self.assertEqual(api.handler(event, None)["statusCode"], 400)
            catalog.assert_not_called()
