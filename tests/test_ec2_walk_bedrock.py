import io
import json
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
