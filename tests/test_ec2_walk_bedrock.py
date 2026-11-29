import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from ec2_walk_bedrock import rank_landmarks


CANDIDATES = [
    {"name": "東京駅", "category": "historic/building", "coordinate": [139.767, 35.681], "distance_delta_m": 44},
    {"name": "日比谷公園", "category": "leisure/park", "coordinate": [139.757, 35.673], "distance_delta_m": 63},
]
PAYLOAD = [
    {"id": 0, "name": "東京駅", "category": "historic/building", "distance_from_target_m": 50},
    {"id": 1, "name": "日比谷公園", "category": "leisure/park", "distance_from_target_m": 50},
]
RELAY_ARN = "arn:aws:lambda:ap-northeast-1:123456789012:function:walking-relay"
SETTINGS = {"TOKYO_WALK_BEDROCK_ENABLED": "1", "TOKYO_WALK_BEDROCK_RELAY_ARN": RELAY_ARN}


@patch.dict("os.environ", SETTINGS)
@patch("ec2_walk_bedrock.runtime")
class BedrockLandmarksTest(unittest.TestCase):
    def test_sends_only_ordinal_public_fields_and_accepts_a_complete_order(self, runtime):
        runtime.return_value.invoke.return_value = {"Payload": io.BytesIO(b"[1,0]")}
        self.assertEqual(rank_landmarks(CANDIDATES), [1, 0])
        request = runtime.return_value.invoke.call_args.kwargs
        self.assertEqual(request["FunctionName"], RELAY_ARN)
        self.assertEqual(request["InvocationType"], "RequestResponse")
        self.assertEqual(json.loads(request["Payload"]), PAYLOAD)

    def test_fails_closed_on_invalid_or_failed_invocation(self, runtime):
        client = runtime.return_value
        for output in (b"[0, 9]", b"[0, 0]", b"[0, true]", b'{"order":[1,0]}', b"[1,0]" + b" " * 252):
            with self.subTest(output=output):
                client.invoke.return_value = {"Payload": io.BytesIO(output)}
                with self.assertLogs("regional-api", level="WARNING"):
                    self.assertIsNone(rank_landmarks(CANDIDATES))
        client.invoke.return_value = {"FunctionError": "Unhandled", "Payload": io.BytesIO(b"[1,0]")}
        with self.assertLogs("regional-api", level="WARNING"):
            self.assertIsNone(rank_landmarks(CANDIDATES))
        client.invoke = Mock(side_effect=ClientError({"Error": {"Code": "AccessDeniedException"}}, "Invoke"))
        with self.assertLogs("regional-api", level="WARNING"):
            self.assertIsNone(rank_landmarks(CANDIDATES))

    def test_single_choice_needs_no_model(self, runtime):
        self.assertIsNone(rank_landmarks(CANDIDATES[:1]))
        runtime.assert_not_called()


class LandmarkRelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "infra" / "bedrock-landmarks" / "handler.py"
        spec = importlib.util.spec_from_file_location("landmark_handler", path)
        assert spec is not None and spec.loader is not None
        cls.relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.relay)

    def test_only_validated_fields_can_reach_the_fixed_model(self):
        with patch.object(self.relay, "runtime") as runtime:
            client = runtime.return_value
            client.converse.return_value = {
                "stopReason": "tool_use",
                "output": {"message": {"content": [
                    {"toolUse": {"name": "rank_landmarks", "input": {"ids": [1, 0]}}},
                ]}},
            }
            self.assertEqual(self.relay.handler(PAYLOAD, None), [1, 0])
            request = client.converse.call_args.kwargs
            self.assertEqual(request["modelId"], self.relay.MODEL_ID)
            self.assertEqual(request["toolConfig"]["toolChoice"], {"tool": {"name": "rank_landmarks"}})
            self.assertEqual(json.loads(request["messages"][0]["content"][0]["text"]), PAYLOAD)
            client.converse.reset_mock()
            with self.assertRaisesRegex(ValueError, "invalid landmark fields"):
                self.relay.handler([{**PAYLOAD[0], "coordinate": [139.77, 35.68]}, PAYLOAD[1]], None)
            client.converse.assert_not_called()
