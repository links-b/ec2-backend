"""Curated cooling spots for the mobile map."""

from ec2_map_data import encode_json, response


PATH = "/v1/cooling-spots"
MUNICIPAL_GUIDE = "https://www.city.minato.tokyo.jp/kankyouseisaku/coolingshelter.html"
WARD_DIRECTORY = "https://www.city.minato.tokyo.jp/documents/148169/20261110.pdf"

SHELTER = "cooling_shelter"
COOL_SHARE = "tokyo_cool_share"

# Keep IDs stable across catalog revisions. Coordinates are building markers.
SPOTS = (
    ("mori-jp-tower", "麻布台ヒルズ森JPタワー", "港区麻布台1-3-1",
     (139.740652, 35.660842), "タワープラザ4階 休憩スペース", (SHELTER,),
     "https://www.azabudai-hills.com/access/"),
    ("garden-plaza", "麻布台ヒルズガーデンプラザ", "港区麻布台1-2-4",
     (139.741776, 35.661993), "ガーデンプラザC 地下1階 マーケット前", (SHELTER,),
     "https://www.azabudai-hills.com/azabudaihillsmarket/service/index.html"),
    ("iikura-ikiiki-plaza", "飯倉いきいきプラザ", "港区東麻布2-16-11",
     (139.740984, 35.656913), "1階ロビー", (SHELTER, COOL_SHARE),
     "https://www.city.minato.tokyo.jp/shisetsu/fukushi/ikiki/09.html"),
    ("azabu-regional-office", "麻布地区総合支所", "港区六本木5-16-45",
     (139.735091, 35.660657), "1階ロビー", (SHELTER, COOL_SHARE),
     "https://www.city.minato.tokyo.jp/shisetsu/kuyakusho/shisho/02.html"),
    ("azabu-civic-center", "麻布区民センター", "港区六本木5-16-45",
     (139.735091, 35.660657), "2階談話室", (SHELTER, COOL_SHARE),
     "https://www.city.minato.tokyo.jp/azabukanri/azabukuminnsenta/sisetugaiyou.html"),
)


def azabudai_catalog():
    features = []
    for identifier, name, address, coordinates, indoor_location, categories, facility_url in SPOTS:
        features.append({
            "type": "Feature",
            "id": identifier,
            "geometry": {"type": "Point", "coordinates": coordinates},
            "properties": {
                "name": name,
                "address": address,
                "categories": categories,
                "indoor_location": indoor_location,
                "position_type": "building",
                "guide_url": MUNICIPAL_GUIDE,
                "facility_url": facility_url,
            },
        })
    return {
        "type": "FeatureCollection",
        "area": "azabudai",
        "verified_on": "2026-11-29",
        "sources": [
            {"name": "東京都熱中症対策ポータル", "url": "https://wbgt.metro.tokyo.lg.jp/effort/coolshare/search.html"},
            {"name": "港区クーリングシェルター施設一覧", "url": WARD_DIRECTORY},
            {"name": "© OpenStreetMap contributors", "url": "https://www.openstreetmap.org/copyright"},
        ],
        "features": features,
    }


AZABUDAI_CATALOG = encode_json(azabudai_catalog())


def cooling_spots(headers):
    return response(AZABUDAI_CATALOG, "application/geo+json", headers, 300)
