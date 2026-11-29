import json
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from ec2_walk_bedrock import MODEL_ID, rank_landmarks


CANDIDATES = [
    {"name": "東京駅", "category": "historic/building", "coordinate": [139.767, 35.681], "distance_delta_m": 44},
    {"name": "日比谷公園", "category": "leisure/park", "coordinate": [139.757, 35.673], "distance_delta_m": 63},
]


class BedrockLandmarksTest(unittest.TestCase):
    @patch.dict("os.environ", {"TOKYO_WALK_BEDROCK_ENABLED": "1"})
    @patch("ec2_walk_bedrock.runtime")
    def test_sends_only_ordinal_public_fields_and_accepts_a_complete_order(self, runtime):
        runtime.return_value.converse.return_value = {"output": {"message": {"content": [{"text": "[1,0]"}]}}}
        self.assertEqual(rank_landmarks(CANDIDATES), [1, 0])
        request = runtime.return_value.converse.call_args.kwargs
        self.assertEqual(request["modelId"], MODEL_ID)
        self.assertEqual(request["inferenceConfig"]["temperature"], 0.01)
        payload = json.loads(request["messages"][0]["content"][0]["text"])
        self.assertEqual(payload, [
            {"id": 0, "name": "東京駅", "category": "historic/building", "distance_from_target_m": 50},
            {"id": 1, "name": "日比谷公園", "category": "leisure/park", "distance_from_target_m": 50},
        ])

    @patch.dict("os.environ", {"TOKYO_WALK_BEDROCK_ENABLED": "1"})
    @patch("ec2_walk_bedrock.runtime")
    def test_accepts_a_fenced_json_array(self, runtime):
        runtime.return_value.converse.return_value = {
            "output": {"message": {"content": [{"text": "```json\n[1,0]\n```"}]}},
        }
        self.assertEqual(rank_landmarks(CANDIDATES), [1, 0])

    @patch.dict("os.environ", {"TOKYO_WALK_BEDROCK_ENABLED": "1"})
    @patch("ec2_walk_bedrock.runtime")
    def test_fails_closed_on_invented_ids_or_denied_invocation(self, runtime):
        client = runtime.return_value
        for output in ("[0, 9]", "[0, 0]", "[0, true]", '{"order":[1,0]}', "text\n```json\n[1,0]\n```"):
            with self.subTest(output=output):
                client.converse.return_value = {"output": {"message": {"content": [{"text": output}]}}}
                with self.assertLogs("regional-api", level="WARNING"):
                    self.assertIsNone(rank_landmarks(CANDIDATES))
        client.converse = Mock(side_effect=ClientError({"Error": {"Code": "AccessDeniedException"}}, "Converse"))
        with self.assertLogs("regional-api", level="WARNING"):
            self.assertIsNone(rank_landmarks(CANDIDATES))

    @patch.dict("os.environ", {"TOKYO_WALK_BEDROCK_ENABLED": "1"})
    @patch("ec2_walk_bedrock.runtime")
    def test_single_choice_needs_no_model(self, runtime):
        self.assertIsNone(rank_landmarks(CANDIDATES[:1]))
        runtime.assert_not_called()
