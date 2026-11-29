"""ヒカゲミチ API（AWS Lambda Function URL）.

GET /v1/health
GET /v1/courses?lat=&lon=&at=<ISO8601>
    現在地と時刻を受け取り、その時刻の太陽位置で各コースの日陰率を計算して
    日陰の多い順に並べて返す。依存ライブラリなし（標準ライブラリのみ）。
"""
import json
import math
import os
import datetime as dt

BASE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(BASE, "courses.json"), encoding="utf-8") as f:
    _raw = json.load(f)
COURSES = _raw.get("courses", _raw) if isinstance(_raw, dict) else _raw

_bpath = os.path.join(BASE, "buildings_plateau.json")
if not os.path.exists(_bpath):
    _bpath = os.path.join(BASE, "buildings.json")
with open(_bpath, encoding="utf-8") as f:
    _bdoc = json.load(f)
BUILDINGS = _bdoc["buildings"]
BUILDINGS_SOURCE = _bdoc.get("source", "OpenStreetMap")

JST = dt.timezone(dt.timedelta(hours=9))

# ---------------------------------------------------------------- 太陽位置
def solar_position(when_utc: dt.datetime, lat: float, lon: float):
    """NOAA の簡易式。戻り値は (高度角 deg, 方位角 deg: 北0・東90)。"""
    jd = when_utc.timestamp() / 86400.0 + 2440587.5
    n = jd - 2451545.0
    L = (280.460 + 0.9856474 * n) % 360.0
    g = math.radians((357.528 + 0.9856003 * n) % 360.0)
    lam = math.radians(L + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.0000004 * n)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (18.697375 + 24.06570982441908 * n) % 24.0
    lst = math.radians((gmst * 15.0 + lon) % 360.0)
    ha = lst - ra
    phi = math.radians(lat)
    alt = math.asin(math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(ha))
    az = math.atan2(-math.sin(ha), math.tan(dec) * math.cos(phi) - math.sin(phi) * math.cos(ha))
    return math.degrees(alt), math.degrees(az) % 360.0


# ---------------------------------------------------------------- 幾何
M_PER_DEG_LAT = 111_320.0


def _m_per_deg_lon(lat):
    return 111_320.0 * math.cos(math.radians(lat))


def _bbox(poly):
    las = [p[0] for p in poly]
    los = [p[1] for p in poly]
    return min(las), max(las), min(los), max(los)


# ---- 空間索引（約 100m 四方のセル）------------------------------------
# 4万棟を総当たりすると1リクエストが分単位になる。セルに入れて近傍だけ見る。
CELL = 0.001  # 度。緯度で約 111m、経度で約 90m


def _cell(lat, lon):
    return (int(lat / CELL), int(lon / CELL))


GRID = {}
for _b in BUILDINGS:
    _bb = _bbox(_b["footprint"])
    _entry = (_bb, _b["footprint"], _b["height_m"])
    la0, la1, lo0, lo1 = _bb
    for _i in range(int(la0 / CELL), int(la1 / CELL) + 1):
        for _j in range(int(lo0 / CELL), int(lo1 / CELL) + 1):
            GRID.setdefault((_i, _j), []).append(_entry)


def _point_in_poly(lat, lon, poly):
    inside = False
    n = len(poly)
    for i in range(n):
        a_la, a_lo = poly[i]
        b_la, b_lo = poly[(i + 1) % n]
        if (a_lo > lon) != (b_lo > lon):
            t = (lon - a_lo) / (b_lo - a_lo)
            if lat < a_la + t * (b_la - a_la):
                inside = not inside
    return inside


def in_shade(lat, lon, alt_deg, az_deg):
    """その点が建物の影に入っているか。太陽と逆方向へ辿って建物に当たるかで判定。"""
    if alt_deg <= 0.5:
        return True  # 日の出前・日没後は全面日陰
    tan_alt = math.tan(math.radians(alt_deg))
    mplon = _m_per_deg_lon(lat)
    # 太陽方向の単位ベクトル（北=+lat, 東=+lon）
    sx = math.sin(math.radians(az_deg))   # 東成分
    sy = math.cos(math.radians(az_deg))   # 北成分
    step = 5.0  # m
    max_d = 260.0
    d = step
    last_cell = None
    bucket = []
    while d <= max_d:
        need_h = d * tan_alt          # この距離で影を落とすのに要る高さ
        la = lat + (sy * d) / M_PER_DEG_LAT
        lo = lon + (sx * d) / mplon
        c = _cell(la, lo)
        if c != last_cell:
            bucket = GRID.get(c, ())
            last_cell = c
        for (mila, mala, milo, malo), foot, h in bucket:
            if h < need_h:
                continue
            if mila <= la <= mala and milo <= lo <= malo:
                if _point_in_poly(la, lo, foot):
                    return True
        d += step
    return False


def densify(poly, step_m=25.0):
    """ポリラインを約 step_m ごとの点列に。"""
    out = []
    for i in range(len(poly) - 1):
        a, b = poly[i], poly[i + 1]
        mplon = _m_per_deg_lon(a[0])
        dx = (b[1] - a[1]) * mplon
        dy = (b[0] - a[0]) * M_PER_DEG_LAT
        dist = math.hypot(dx, dy)
        n = max(1, int(dist // step_m))
        for k in range(n):
            t = k / n
            out.append([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t])
    out.append(poly[-1])
    return out


# ---------------------------------------------------------------- ハンドラ
def _resp(code, body):
    return {
        "statusCode": code,
        "headers": {
            "content-type": "application/json; charset=utf-8",
            "cache-control": "no-store",
        },
        "body": json.dumps(body, ensure_ascii=False),
    }


def _haversine(a_la, a_lo, b_la, b_lo):
    dx = (b_lo - a_lo) * _m_per_deg_lon(a_la)
    dy = (b_la - a_la) * M_PER_DEG_LAT
    return math.hypot(dx, dy)


def handler(event, context):
    path = (event.get("rawPath") or "/").rstrip("/") or "/"
    method = (((event.get("requestContext") or {}).get("http") or {}).get("method") or "GET")
    if method == "OPTIONS":
        return {"statusCode": 204, "headers": {"access-control-max-age": "86400"}, "body": ""}
    q = event.get("queryStringParameters") or {}

    if path in ("/", "/v1/health"):
        return _resp(200, {
            "ok": True,
            "service": "hikagemichi-api",
            "courses": len(COURSES),
            "buildings": len(BUILDINGS),
            "buildings_source": BUILDINGS_SOURCE,
            "region": os.environ.get("AWS_REGION"),
        })

    if path != "/v1/courses":
        return _resp(404, {"error": "not found", "path": path})

    try:
        lat = float(q.get("lat", 35.6626))
        lon = float(q.get("lon", 139.7414))
    except ValueError:
        return _resp(400, {"error": "lat/lon must be numbers"})

    at = q.get("at")
    if at:
        try:
            # 素の "+" が URL デコードで空白になる事故を吸収する
            at_fixed = at.strip()
            if len(at_fixed) > 6 and at_fixed[-6] == " " and at_fixed[-3] == ":":
                at_fixed = at_fixed[:-6] + "+" + at_fixed[-5:]
            when = dt.datetime.fromisoformat(at_fixed.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=JST)
        except ValueError:
            return _resp(400, {"error": "at must be ISO8601"})
    else:
        when = dt.datetime.now(dt.timezone.utc)
    when_utc = when.astimezone(dt.timezone.utc)

    alt, az = solar_position(when_utc, lat, lon)

    out = []
    for c in COURSES:
        pts = densify(c["polyline"])
        # 歩道の幅を見る: 中心線と、進行方向の左右 5m の3点。1つでも日陰なら
        # 「影側を選んで歩ける」とみなす（歩行者は実際そう歩く）。
        center = [in_shade(p[0], p[1], alt, az) for p in pts]
        flags = []
        for i, p in enumerate(pts):
            if center[i]:
                flags.append(True)
                continue
            q = pts[i + 1] if i + 1 < len(pts) else pts[i - 1]
            mplon = _m_per_deg_lon(p[0])
            dx = (q[1] - p[1]) * mplon
            dy = (q[0] - p[0]) * M_PER_DEG_LAT
            n_ = math.hypot(dx, dy) or 1.0
            # 進行方向に垂直な単位ベクトル
            ox, oy = -dy / n_, dx / n_
            hit = False
            for side in (5.0, -5.0):
                la = p[0] + (oy * side) / M_PER_DEG_LAT
                lo = p[1] + (ox * side) / mplon
                if in_shade(la, lo, alt, az):
                    hit = True
                    break
            flags.append(hit)
        ratio = sum(flags) / len(flags) if flags else None
        start = c["polyline"][0]
        item = dict(c)
        item["shade_ratio_now"] = round(ratio, 3)
        item["shade_ratio_centerline_now"] = round(sum(center) / len(center), 3) if center else None
        item["shade_points"] = [
            {"lat": round(p[0], 6), "lon": round(p[1], 6),
             "shade": bool(f), "shade_center": bool(cc)}
            for p, f, cc in zip(pts, flags, center)
        ]
        item["distance_from_you_m"] = round(_haversine(lat, lon, start[0], start[1]))
        out.append(item)

    out.sort(key=lambda c: (-c["shade_ratio_now"], c["distance_from_you_m"]))
    for i, c in enumerate(out, 1):
        c["rank"] = i

    return _resp(200, {
        "generated_at": when_utc.isoformat(),
        "requested_at_jst": when.astimezone(JST).isoformat(),
        "origin": {"lat": lat, "lon": lon},
        "sun": {
            "elevation_deg": round(alt, 2),
            "azimuth_deg": round(az, 2),
            "daylight": alt > 0.5,
        },
        "attribution": "LINKS:POWER of DATA x DATA 2026ハッカソンイベント",
        "buildings_source": BUILDINGS_SOURCE,
        "buildings_count": len(BUILDINGS),
        "courses": out,
    })
