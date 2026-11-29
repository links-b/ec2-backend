"""Amazon Location Places search on the authenticated regional API."""

from math import asin, cos, radians, sin, sqrt
import re
import unicodedata

from ec2_map_data import MapDataError

PATH = "/v1/places/search"
TOKYO = (139.76713, 35.68124)
STATION = {"train_station", "underground_train-subway", "light_rail_station",
           "commuter_rail_station"}
CATEGORIES = {
    "カフェ": "coffee_shop", "喫茶店": "coffee_shop", "coffee shop": "coffee_shop",
    "cafe": "coffee_shop", "コンビニ": "convenience_store",
}
NEARBY = re.compile(r"(.+?)(?:で|周辺の|周辺で|付近の|近くの|\s+)\s*(.+)")
ADDRESS = re.compile(r"〒|[0-9]+(?:\s*[-‐−]\s*[0-9]+|丁目|番地|番|号)")
SOURCE = {"name": "Amazon Location Service", "api": "Places V2",
          "attribution_url": "https://docs.aws.amazon.com/location/latest/developerguide/data-attribution.html"}
_client = None


def client():
    global _client
    if _client is None:
        import boto3
        from botocore.config import Config
        _client = boto3.client("geo-places", config=Config(connect_timeout=.7, read_timeout=1.2,
                                                          retries={"total_max_attempts": 1}))
    return _client


def point(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    x, y = value
    if (type(x) in (int, float) and type(y) in (int, float) and -180 <= x <= 180 and -90 <= y <= 90):
        return x, y
    return None


def distance(a, b):
    x, y = map(radians, a)
    lon, lat = map(radians, b)
    h = sin((lat - y) / 2)**2 + cos(y) * cos(lat) * sin((lon - x) / 2)**2
    return 12_742_000 * asin(sqrt(min(h, 1)))


def category_ids(item):
    return [cat["Id"] for cat in item.get("Categories", ()) if cat.get("Id")]


def primary_category(item):
    categories = item.get("Categories", [])
    return next((cat.get("Id") for cat in categories if cat.get("Primary")),
                categories[0].get("Id") if categories else None)


def station_name(name):
    name = unicodedata.normalize("NFKC", name).casefold().strip()
    name = re.sub(r"\s*\([^()]*\)\s*$", "", name)
    name = re.sub(r"^(?:jr\s*|東京メトロ\s*|都営地下鉄\s*)", "", name)
    return name.removesuffix(" station").removesuffix("駅").strip()


def fetch(operation, **kwargs):
    try:
        response = getattr(client(), operation)(Language="ja", IntendedUse="SingleUse", **kwargs)
    except Exception as exc:
        # Never return or log provider errors that can contain the user's query.
        raise MapDataError(503, "place_search_unavailable") from exc
    return response.get("ResultItems", [])


def search(fields):
    q = fields.get("q", "").strip()
    query = " ".join(unicodedata.normalize("NFKC", q).split()).replace("亰", "京")
    limit = fields.get("limit", "8")
    if not (2 <= len(q) <= 80 and 2 <= len(query) <= 80) or any(ord(ch) < 32 for ch in q):
        raise MapDataError(400, "invalid_search")
    if not re.fullmatch(r"[1-9]|1[0-9]|20", limit):
        raise MapDataError(400, "invalid_limit")
    limit = int(limit)
    bias = None
    if {"lat", "lon"} & fields.keys():
        try:
            bias = point((float(fields["lon"]), float(fields["lat"])))
        except (KeyError, ValueError):
            pass
        if bias is None:
            raise MapDataError(400, "invalid_search")

    named = NEARBY.fullmatch(query)
    area = named[1].strip() if named and named[2].strip().casefold() in CATEGORIES else None
    keyword = named[2].strip() if area else query.removeprefix("近くの").strip()
    category = CATEGORIES.get(keyword.casefold())
    center = bias or TOKYO
    options = {"BiasPosition": list(center), "Filter": {"IncludeCountries": ["JPN"]}}
    if category:
        if area:
            locations = fetch("search_text", QueryText=area, MaxResults=5, **options)
            location = next((point(item.get("Position")) for item in locations
                             if item.get("PlaceType") != "PointOfInterest" and point(item.get("Position"))), None)
            if location is None:
                location = next((p for item in locations if (p := point(item.get("Position")))), None)
            if location is None:
                raise MapDataError(404, "search_area_not_found")
            center = location
        items = fetch("search_nearby", QueryPosition=list(center), QueryRadius=2000,
                      Filter={"IncludeCategories": [category]}, MaxResults=min(30, max(limit * 2, 12)))
        items = [item for item in items if point(item.get("Position")) and primary_category(item) == category]
        items.sort(key=lambda item: distance(center, item["Position"]))
        return collection(items, limit, center, "nearby")
    if ADDRESS.search(query):
        items = fetch("geocode", QueryText=query, MaxResults=limit, **options)
        return collection(items, limit, bias, "address")
    items = fetch("search_text", QueryText=query, MaxResults=min(20, max(limit, 6)), **options)
    return collection(items, limit, bias, "text")


def collection(items, limit, center, mode):
    features, stations, seen = [], [], set()
    for item in items:
        name, identity, position = item.get("Title"), item.get("PlaceId"), point(item.get("Position"))
        if not name or not identity or identity in seen or not position:
            continue
        categories = category_ids(item)
        kind = item.get("PlaceType")
        if STATION.intersection(categories):
            key = station_name(name)
            if key and any(key == other and distance(position, previous) <= 500 for other, previous in stations):
                continue
            stations.append((key, position))
            category = "railway/station"
        elif "coffee_shop" in categories:
            category = "amenity/cafe"
        else:
            category = categories[0] if categories else kind or "place"
        props = {"name": name, "category": category, "place_id": identity, "place_type": kind,
                 "address": item.get("Address", {}).get("Label"), "categories": categories}
        if center is not None:
            props["distance_m"] = round(distance(center, position))
        features.append({"type": "Feature", "id": f"amazon-location/{identity}", "properties": props,
                         "geometry": {"type": "Point", "coordinates": position}})
        seen.add(identity)
        if len(features) >= limit:
            break
    result = {"type": "FeatureCollection", "features": features, "source": SOURCE,
              "attribution": "Powered by Amazon Location Service", "search_mode": mode}
    if mode == "nearby":
        result["search_center"] = center
    return result
