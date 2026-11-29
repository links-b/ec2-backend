#!/usr/bin/env python3
"""国土交通省 Project PLATEAU の LOD2 建物（実測高さつき）を影の計算用に落とす。

出典: indigo-lab/plateau-lod2-mvt（東京23区 LOD2 を MVT に加工した公開タイル）
      https://indigo-lab.github.io/plateau-lod2-mvt/{z}/{x}/{y}.pbf
      source-layer = "bldg"、属性 z = 実測高さ(m)、maxzoom 16

    python3 fetch_plateau.py --bbox 35.650,139.728,35.674,139.754 -o buildings.json

出力は {"source":..., "buildings":[{"footprint":[[lat,lon],...],"height_m":..}]}。
footprint は外周のみ（影の判定に穴は要らない）。
"""
import argparse
import json
import math
import urllib.request

import mapbox_vector_tile

TILES = "https://indigo-lab.github.io/plateau-lod2-mvt/{z}/{x}/{y}.pbf"
Z = 16
UA = "gashin-ws-hikagemichi/1.0 (LINKS hackathon 2026)"


def deg2tile(lat, lon, z):
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    la = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(la)) / math.pi) / 2.0 * n)
    return x, y


def tile_bounds(x, y, z):
    n = 2 ** z
    lon1 = x / n * 360.0 - 180.0
    lon2 = (x + 1) / n * 360.0 - 180.0
    lat1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    lat2 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    return lat2, lon1, lat1, lon2   # south, west, north, east


def fetch(x, y, z):
    req = urllib.request.Request(TILES.format(z=z, x=x, y=y), headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as f:
            return f.read()
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bbox", default="35.650,139.728,35.674,139.754",
                    help="south,west,north,east")
    ap.add_argument("-o", "--out", default="buildings.json")
    ap.add_argument("--min-height", type=float, default=3.0)
    a = ap.parse_args()

    s, w, n, e = [float(v) for v in a.bbox.split(",")]
    x0, y0 = deg2tile(n, w, Z)
    x1, y1 = deg2tile(s, e, Z)

    out, seen, tiles = [], set(), 0
    for x in range(min(x0, x1), max(x0, x1) + 1):
        for y in range(min(y0, y1), max(y0, y1) + 1):
            raw = fetch(x, y, Z)
            if not raw:
                continue
            tiles += 1
            data = mapbox_vector_tile.decode(raw)
            layer = data.get("bldg")
            if not layer:
                continue
            extent = layer.get("extent", 4096)
            ts, tw, tn, te = tile_bounds(x, y, Z)
            for feat in layer["features"]:
                h = feat["properties"].get("z")
                if h is None or float(h) < a.min_height:
                    continue
                geom = feat["geometry"]
                rings = []
                if geom["type"] == "Polygon":
                    rings = [geom["coordinates"][0]]
                elif geom["type"] == "MultiPolygon":
                    rings = [p[0] for p in geom["coordinates"]]
                for ring in rings:
                    poly = []
                    for px, py in ring:
                        lon = tw + (px / extent) * (te - tw)
                        lat = ts + (py / extent) * (tn - ts)
                        poly.append([round(lat, 6), round(lon, 6)])
                    if len(poly) < 3:
                        continue
                    la = sum(p[0] for p in poly) / len(poly)
                    lo = sum(p[1] for p in poly) / len(poly)
                    if not (s <= la <= n and w <= lo <= e):
                        continue
                    key = (round(la, 5), round(lo, 5), round(float(h)))
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({"footprint": poly, "height_m": round(float(h), 1)})

    doc = {
        "source": "国土交通省 Project PLATEAU 東京23区 LOD2 建築物"
                  "（indigo-lab/plateau-lod2-mvt が MVT に加工）",
        "bbox": [s, w, n, e],
        "zoom": Z,
        "tiles_fetched": tiles,
        "buildings": out,
    }
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    hs = sorted((b["height_m"] for b in out), reverse=True)
    print(f"タイル {tiles} 枚 → 建物 {len(out)} 棟  "
          f"最高 {hs[0] if hs else 0}m  中央 {hs[len(hs)//2] if hs else 0}m  → {a.out}")


if __name__ == "__main__":
    main()
