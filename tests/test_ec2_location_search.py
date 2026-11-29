import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote

import ec2_catalog_lambda as edge
import ec2_location_search as places
from ec2_map_data import MapDataError
from ec2_request_identity import LEAF_HEADER


def item(name, identity, lon=139.76, category="train_station", kind="PointOfInterest"):
    return {"Title": name, "PlaceId": identity, "Position": [lon, 35.68],
            "Categories": [{"Id": category}] if category else [], "PlaceType": kind,
            "Address": {"Label": "東京都千代田区"}}


class SearchTests(TestCase):
    @patch.object(places, "client")
    def test_named_area_overrides_position_and_orders_by_distance(self, get_client):
        provider = get_client.return_value
        provider.search_text.return_value = {"ResultItems": [
            item("丸の内カフェ", "poi", 139.77, "coffee_shop"),
            item("丸の内", "area", category="", kind="SubDistrict"),
        ]}
        shop = item("souvenir", "souvenir", 139.76, "souvenir_shop")
        shop["Categories"] = [{"Id": "souvenir_shop", "Primary": True}, {"Id": "coffee_shop", "Primary": False}]
        provider.search_nearby.return_value = {"ResultItems": [
            shop,
            item("far", "far", 139.77, "coffee_shop"),
            item("near", "near", 139.761, "coffee_shop"),
        ]}
        result = places.search({"q": "丸の内でカフェ", "limit": "2", "lon": "139.70", "lat": "35.7"})
        self.assertEqual(result["search_center"], (139.76, 35.68))
        self.assertEqual([el["properties"]["name"] for el in result["features"]], ["near", "far"])
        self.assertEqual(provider.search_text.call_args.kwargs["QueryText"], "丸の内")
        self.assertEqual(provider.search_nearby.call_args.kwargs["Filter"], {"IncludeCategories": ["coffee_shop"]})

    @patch.object(places, "client")
    def test_station_names_consolidated_only_locally_and_alias_sent(self, get_client):
        provider = get_client.return_value
        provider.search_text.return_value = {"ResultItems": [
            item("東京駅", "first"), item("JR 東京駅（地下）", "second", 139.761),
            item("東京駅", "separate", 139.9),
            item("東京駅", "cafe", 139.761, "coffee_shop"),
        ]}
        result = places.search({"q": "東亰駅"})
        self.assertEqual([el["properties"]["place_id"] for el in result["features"]],
                         ["first", "separate", "cafe"])
        self.assertEqual(provider.search_text.call_args.kwargs["QueryText"], "東京駅")

    @patch.object(places, "client")
    def test_address_uses_geocode_with_single_use(self, get_client):
        provider = get_client.return_value
        provider.geocode.return_value = {"ResultItems": [item("住所", "address", category="", kind="PointAddress")]}
        result = places.search({"q": "千代田区丸の内１-９-１"})
        self.assertEqual(result["search_mode"], "address")
        self.assertEqual(result["features"][0]["id"], "amazon-location/address")
        self.assertEqual(result["features"][0]["geometry"]["coordinates"], (139.76, 35.68))
        self.assertEqual(provider.geocode.call_args.kwargs["IntendedUse"], "SingleUse")
        self.assertEqual(provider.geocode.call_args.kwargs["QueryText"], "千代田区丸の内1-9-1")

    @patch.object(places, "client")
    def test_invalid_or_missing_bias_and_provider_error(self, get_client):
        for fields in ({"q": "東"}, {"q": "東京", "lat": "35"}, {"q": "東京", "lat": "NaN", "lon": "139"}):
            with self.assertRaises(MapDataError) as failed:
                places.search(fields)
            self.assertEqual(failed.exception.status, 400)
        get_client.assert_not_called()
        get_client.return_value.search_text.side_effect = RuntimeError("private query")
        with self.assertRaises(MapDataError) as failed:
            places.search({"q": "東京"})
        self.assertEqual((failed.exception.status, failed.exception.code), (503, "place_search_unavailable"))

    @patch.object(edge, "trusted_target", return_value=True)
    @patch.object(places, "client")
    def test_edge_keeps_verified_identity_and_geojson_no_store(self, get_client, _target):
        get_client.return_value.search_text.return_value = {"ResultItems": [item("東京駅", "tokyo")]}
        event = {"httpMethod": "GET", "path": places.PATH,
                 "multiValueQueryStringParameters": {"q": [quote("東京駅")]}}
        self.assertEqual(edge.handler(event, None)["statusCode"], 403)
        get_client.assert_not_called()
        event["multiValueHeaders"] = {LEAF_HEADER.lower(): ["-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----"]}
        reply = edge.handler(event, None)
        self.assertEqual(reply["statusCode"], 200)
        self.assertEqual(reply["multiValueHeaders"]["Cache-Control"], ["private, no-store"])
        self.assertEqual(reply["multiValueHeaders"]["Content-Type"], ["application/geo+json"])
        self.assertEqual(json.loads(reply["body"])["features"][0]["properties"]["name"], "東京駅")
