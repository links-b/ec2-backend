import json
import unittest
from unittest.mock import patch

import handler


PAYLOAD = [
    {"id": 0, "name": "東京駅", "category": "historic/building", "distance_from_target_m": 50},
    {"id": 1, "name": "日比谷公園", "category": "leisure/park", "distance_from_target_m": 50},
]

class LandmarkRelayTest(unittest.TestCase):
    def test_only_validated_fields_can_reach_the_fixed_model(self):
        with patch.object(handler, "runtime") as runtime:
            client = runtime.return_value
            client.converse.return_value = {
                "stopReason": "tool_use",
                "output": {"message": {"content": [
                    {"toolUse": {"name": "rank_landmarks", "input": {"ids": [1, 0]}}},
                ]}},
            }
            self.assertEqual(handler.handler(PAYLOAD, None), [1, 0])
            request = client.converse.call_args.kwargs
            self.assertEqual(request["modelId"], handler.MODEL_ID)
            self.assertEqual(request["toolConfig"]["toolChoice"], {"tool": {"name": "rank_landmarks"}})
            self.assertEqual(json.loads(request["messages"][0]["content"][0]["text"]), PAYLOAD)
            client.converse.reset_mock()
            with self.assertRaisesRegex(ValueError, "invalid landmark fields"):
                handler.handler([{**PAYLOAD[0], "coordinate": [139.77, 35.68]}, PAYLOAD[1]], None)
            client.converse.assert_not_called()
