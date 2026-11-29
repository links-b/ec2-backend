# SCHEMA — 各ファイルのキーと型と意味

件数・キーの一覧は**すべて実際にファイルを開いて数えた値**（2026-11-29 10:27 JST のスナップショット）。
推測は書いていません。取れなかった項目は `null` と、なぜ取れなかったかを書いています。

**座標の順序**: `courses.json` の `polyline` は **`[緯度, 経度]`**、`spots` は `lat`/`lon`、
`azabudai/*.json` は `lat`/**`lng`**。GeoJSON（経度,緯度）とは逆です。詳細は README の表。

---

## 1. `courses/courses.json` — 50,591 バイト

トップレベル（6キー）:

| キー | 型 | 意味 |
|---|---|---|
| `generated_at` | string | `"2026-11-29T09:42:37+0900"`。この日陰率を計算した時刻 |
| `center` | object | `{"lat": 35.6626, "lon": 139.7414}`。麻布台ヒルズ中央広場。全コースの発着点 |
| `attribution` | string | `"© OpenStreetMap contributors / PLATEAU 2022 東京23区 / LINKS:POWER of DATA x DATA 2026ハッカソンイベント"` |
| `shade` | object | 日陰計算のメタ（下記） |
| `photo_credits` | object | 写真11件のクレジット。キーは**拡張子なし**のファイル名（`spots[].photo` は `.jpg` つき） |
| `courses` | array[4] | コース本体 |

### `shade`（6キー）

| キー | 型 | 値 |
|---|---|---|
| `date` | string | `"2026-11-29"` |
| `canonical_time_jst` | string | `"13:00"`。代表時刻 |
| `method` | string | 手法の一行説明 |
| `note` | string | 「中心線と左右5mの3点のどれかが影なら日陰」「街路樹を含まないので過小評価側」 |
| `params` | object | `sample_m: 10`, `ray_step_m: 4`, `default_height_m: 9.0`, `eye_m: 1.5`, `sidewalk_offset_m: 5.0` |
| `sun` | object | `"10:00"`〜`"14:00"` の5キー。各 `elevation_deg` / `azimuth_deg` / `declination_deg` / `eot_min` |

`sun` の実値（13:00 が代表）: 10:00 → 29.142°/156.164°、11:00 → 32.493°/171.947°、
12:00 → 32.439°/188.495°、**13:00 → 28.988°/204.230°**、14:00 → 22.672°/218.059°。
方位角は北=0、東=90（時計回り）。

### `photo_credits.<key>`（6キー）

`commons_file`（Commons のファイル名）/ `author`（作者）/ `license`（`CC0` `CC BY 4.0` `CC BY 3.0`
`CC BY-SA 3.0` `CC BY-SA 4.0` のどれか）/ `license_url` / `credit`（全件 `"Own work"`）/ `page`（解説ページ URL）。
全11件。`photos/photos.json` は同じ内容に **S3 の URL** と `used_by_spots`（何スポットから参照されているか）を足したもの。

### `courses[]`（13キー・4件）

| キー | 型 | 意味 | 実値 |
|---|---|---|---|
| `id` | string | `c1`〜`c4` | — |
| `name` | string | コース名 | 下表 |
| `summary` | string | 2〜3文の紹介文（日本語・アプリにそのまま出す文章） | — |
| `distance_m` | int | Valhalla の along-graph 距離（m） | 3458 / 3343 / 3508 / 3476 |
| `duration_min` | int | **徒歩1分=80m 換算**（不動産の公正競争規約と同じ） | 43 / 42 / 44 / 43 |
| `duration_min_valhalla` | int | Valhalla 自身の推定（横断待ちを重く見る） | 58 / 53 / 55 / 54 |
| `shade_ratio` | float | **13:00 の日陰率**（中心線＋左右5mの3点のどれかが影） | 0.452 / 0.704 / 0.602 / 0.563 |
| `shade_ratio_centerline` | float | 道の中心線だけで数えた日陰率 | 0.331 / 0.513 / 0.455 / 0.244 |
| `shade_ratio_by_time` | object | `"10:00"`〜`"14:00"` の5キー → float | 下表 |
| `shade_ratio_by_default_height` | object | `"6m"` `"9m"` `"15m"` → float。高さタグ無しの建物を何mと仮定したかの感度 | 下表 |
| `shade_samples` | int | 日陰判定した標本点の数（10m 間隔に打ち直した後） | 347 / 335 / 352 / 348 |
| `polyline` | array[[lat, lon]] | **[緯度, 経度] の順**。Valhalla(OSM) 歩行者プロファイルの実経路。始点と終点は同一（ループ） | 212 / 217 / 198 / 182 点 |
| `spots` | array[object] | 立ち寄り地点（下記）。**先頭が発、末尾が同じ場所への帰着** | 5 / 5 / 5 / 4 件 |

| id | name | 距離 | 所要 | 13:00 日陰率 | 中心線のみ |
|---|---|---|---|---|---|
| c1 | 東京タワーを見上げて増上寺へ | 3,458 m | 43 分 | 45.2% | 33.1% |
| c2 | 出世の石段をのぼって虎ノ門の谷へ | 3,343 m | 42 分 | 70.4% | 51.3% |
| c3 | けやき坂から毛利家のひょうたん池へ | 3,508 m | 44 分 | 60.2% | 45.5% |
| c4 | 麻布十番から仙台坂の寺町へ | 3,476 m | 43 分 | 56.3% | 24.4% |

`shade_ratio_by_time` / `shade_ratio_by_default_height`:

| id | 10:00 | 11:00 | 12:00 | 13:00 | 14:00 | 6m 仮定 | 9m 仮定 | 15m 仮定 |
|---|---|---|---|---|---|---|---|---|
| c1 | 0.444 | 0.369 | 0.349 | 0.452 | 0.438 | 0.418 | 0.452 | 0.473 |
| c2 | 0.681 | 0.609 | 0.570 | 0.704 | 0.791 | 0.681 | 0.704 | 0.758 |
| c3 | 0.730 | 0.645 | 0.585 | 0.602 | 0.653 | 0.560 | 0.602 | 0.690 |
| c4 | 0.540 | 0.466 | 0.336 | 0.563 | 0.598 | 0.480 | 0.563 | 0.649 |

### `courses[].spots[]`（7キー・全19行）

| キー | 型 | 意味 |
|---|---|---|
| `name` | string | スポット名（ゴールは `"麻布台ヒルズ 中央広場（ゴール）"` と括弧つき） |
| `lat` | float | 緯度 |
| `lon` | float | 経度（**ここは `lon`。`azabudai/` 側は `lng`**） |
| `photo` | string \| **null** | `photos/photos.json` のキー（`.jpg` つき）。**1件だけ `null`**（c2 の「東京エディション虎ノ門（神谷町トラストタワー）」。ja.wikipedia の pageimages がリダイレクト先のロゴ SVG を返したため、埋めずに `null` にした） |
| `note` | string \| null | 由来・見どころ・日陰の付き方の説明文。**発着点の「麻布台ヒルズ 中央広場」は 8行すべて `null`** |
| `arrive_min` | int | コース開始から何分で着くか（`duration_min` と同じ 80m/分 換算） |
| `shaded_at_13` | bool | 13:00 にそのスポット自体が影の中か |

写真の参照回数: `azabudai-hills.jpg` が 8回（4コース × 発・着）、他の10枚が各1回、`null` が1回。計19行。

---

## 2. `photos/photos.json` — 6,736 バイト

`{"note", "s3_base", "count": 11, "photos": {<ファイル名>: {...}}}`。
各エントリ: `url`（S3 の完全 URL）/ `spot_photo_key`（`courses.json` の `spots[].photo` と一致）/
`used_by_spots`（int）/ `commons_file` / `commons_page` / `author` / `license` / `license_url` / `credit`。
**画像の実体はこの repo に入っていません。** S3 の11本すべてが 2026-11-29 に HTTP 206 で取得できることを確認。

`photos/credits_legacy.json`（2,792 バイト・10件）は**旧ファイル名の古い組**で、`courses.json` とは対応しません。
参照しないでください（履歴として残しているだけ）。

---

## 3. `azabudai/` — 麻布台まわりの地点・屋内の台帳

**全ファイルで座標キーは `lat` / `lng`**（`lon` ではない）。緯度経度は WGS84 の十進度。
元の台帳は `gashin-ws/_tools/llmmap/towns/azabudai/` にあり、**この repo のコピーが 2026-11-29 10:27 JST の確定値**。

### 3.1 `places.json` — 82,828 バイト・**165 件**

`{"town": "azabudai", "places": [...], "count": 77}`。
**トップレベルの `count` は 77 で、実際の `places` の長さ 165 と合っていません**（台帳を足したときに
更新されなかった残骸）。**`count` を信じず `len(places)` を使ってください。**

`places[]` に現れるキー（全21種。全件に全部あるわけではない）:
`slug` `name` `aliases` `kind` `lat` `lng` `address` `status` `exterior` `entrances` `nearest`
`landmarks_around` `official_access` `floors` `sources` `confidence` `notes` `note` `score`
`status_note` `verified_at`

| キー | 型 | 意味 |
|---|---|---|
| `slug` | string | 一意キー。OSM 由来は `osm-node-<id>`、手入力は `kamiyacho-exit-5` のような人の付けた名前 |
| `name` | string | 名称 |
| `aliases` | array[string] | 別名・通称 |
| `kind` | string | 種別。`public` 79 / `store` 44 / `station` 19 / `mall` 7 / `複合施設` 4 / `subway_entrance` 2 / `寺社` 2 / `公園` 2 / `square` `building` `観光` `庭園` `商店街` `美術館` 各1。**英語と日本語が混在**（OSM 由来は英語、手入力は日本語）。正規化は未実施 |
| `lat` / `lng` | float | 座標 |
| `address` | string \| null | 住所。OSM 由来はほぼ `null` |
| `status` | string \| null | `open` 150 件 / `null` 15 件 |
| `exterior` | string \| null | 外観の説明（未調査は `null`） |
| `entrances` | array | 入口（人が調べた分。機械導出は `entrances_derived.json` が別にある） |
| `nearest` | object | 最寄り駅・出口 |
| `landmarks_around` | array | 周囲の目印 |
| `official_access` | string \| null | 公式サイトのアクセス記述 |
| `floors` | — | フロア情報（未調査は `null`） |
| `sources` | array[string] | 出典。**`"手入力 2026-11-29（OSM の名前つきの点と公式サイトの位置。現地未確認）"` が 12 件**（＝手で足した分）。`"公式サイト azabudai-hills.com（2026-11-28）"` が 7 件。残りは `"OSM node/<id>"` |
| `confidence` | string \| null | `low` 150 / `medium` 12 / `null` 3。**`high` は1件もない＝全件が現地未確認** |
| `notes` | string | 「OSM から機械で起こした。外観・入口・階は未調査」等 |

### 3.2 `shops_index.json` — 184,155 バイト・**461 件**

`{"town", "件数": 461, "note", "shops": [...]}`（**件数のキー名が日本語の `件数`**）。
`note` 原文: 「館の中の店。source=公式 は公式サイトの店舗一覧を機械が取った物、公式の図 は公式のフロアマップを
AIが読んだ物。**どちらも現地未確認**（人が歩いて確かめた物はまだ無い）」。

`shops[]`（12キー・全件に揃っている）:
`name` / `floor`（階・不明は `null`）/ `where`（フロア図上の位置の言葉。例 `"中央上部"`）/ `genre` /
`yomi`（読み・`null` 多数）/ `tower`（棟・`null` 多数）/ `facility`（施設 slug）/ `facility_name`（施設名）/
`place_slug`（`places.json` の `slug` と対応）/ `lat` / `lng` / `source`。

**`lat`/`lng` は 461 件すべてに入っていますが、これは施設の代表座標で、店ごとの実測ではありません**
（同じ施設の店は同じ座標になります）。`source` は `公式の図` 290 件 / `公式` 171 件。

施設の内訳（17施設）: 麻布台ヒルズマーケット 180 / 虎ノ門ヒルズ 86 / 東京慈恵会医科大学附属病院 47 /
Shinanoya 36 / 国際医療福祉大学三田病院 28 / 虎の門病院 20 / 麻布台ヒルズ ガーデンプラザD 15 /
NHK放送博物館 13 / 港区立みなと科学館 8 / 六本木 7 / 溜池山王 4 / 麻布区民センター 4 /
麻布地区総合支所 4 / 銀座線 溜池山王駅 4 / 明治屋 3 / 菊池寛実記念智美術館 1 / KOJIMA 1。

### 3.3 `facilities.json` — 12,924 バイト・**64 件**

`{"at": "linkvenue.py", "note", "map": {...64}, "why": {...64}}`。
`map` は `place slug → 構内図のある館の slug`（現状は全件が自分自身を指す恒等写像）。
`why` は `slug → {"name", "venue", "m"（何m離れているか）, "なぜ"（キー名が日本語）}`。
**ここは「どの place に構内図があるか」の索引**で、構内図そのものは `gashin-ws/_tools/venue/data/<slug>` 側にあり、
この repo には含めていません。

### 3.4 `entrances_derived.json` — 179,368 バイト・**89 施設 / 232 レコード**

`{"town", "note": "機械が導出した入口の座標。", "entrances": {<place slug>: [ {...}, ... ]}}`。

`entrances[*][]`（15キー）:

| キー | 型 | 意味 |
|---|---|---|
| `name` | string | 入口の呼び名（例 `"入口（ANYTIME FITNESS の見える側）"`） |
| `lat` / `lng` | float | **建物の中の点ではなく「そこから入口が見える歩道側の地点」**。ここが重要 |
| `method` | string | 全件 `"streetview+codex"` |
| `confidence` | string | 全件 `"low"`（＝現地未確認） |
| `faces` | string | どの通りに面しているか |
| `level` | int \| null | 階。ほぼ `null` |
| `step` | string | `no` / `yes` / `不明` |
| `auto_door` | string | `自動ドア` / `不明` など |
| `tactile` | string | 点字ブロックの有無 |
| `canopy` | string | 庇の有無（`yes`＝雨に濡れない） |
| `panoid` | string | 読んだ Street View のパノラマ ID |
| `sv_date` | string | その写真の撮影年月（例 `"2016-06"`）。**古い写真の読みは当てにならない** |
| `signs` | array[string] | 写真から読めた看板の文字 |
| `note` | string | 「Street View を Codex が読んで決めた**歩道側の地点**（建物の中の点ではない）」＋読めなかったことの注記 |

### 3.5 `corridors.json` — 20,353 バイト・**10 区間**

`{"town", "center": {"lat","lng"}, "note": "人が書いた区間の道案内。ここが埋まるほど案内が良くなる", "corridors": [...]}`。

`corridors[]`（14キー）: `slug` / `from`（起点 slug）/ `to`（終点 slug）/ `via`（経由の一行）/
`distance_m` / `minutes` / `covered`（屋根があるか・bool）/ `level`（例 `"B2F→B1F"`）/
`barrier_free`（bool）/ `legs`（array）/ `hazards`（array[string]・注意点）/ `sources` / `confidence` / `notes`。

`legs[]`: `text`（人が書いた案内文・数文）/ `landmark` / `side`（`left`/`right`/`null`）/
`source`（`公式の図` / `台帳`）/ `lat` / `lng`。

**これが屋内・地下の歩行グラフの素**です。例: `kamiyacho-5-to-mori-jp-tower` は
日比谷線 神谷町駅 B2F ホーム →（中目黒寄りの端のエレベーター）→ B1F 西改札 → 5番出口の地下通路 →
麻布台ヒルズ B1F → 森JPタワー、`distance_m: 600` / `minutes: 8` / `covered: true` / `barrier_free: true`。
`hazards` に「ホームの中目黒寄りの端まで歩く必要がある（北千住寄りの改札からは麻布台ヒルズへ行けない）」
のような**実際に歩いた人でなければ書けない情報**が入っています。

### 3.6 `corridors_auto.json` — 865,092 バイト・**50 区間 / leg 403 / shot 795**

`{"town", "source": "streetview + codex vision + claude writing", "note", "corridors": [...50]}`。
`note` 原文: 「機械が Street View を読んで起こした区間。人が書いた corridors.json とは別。
confidence は low 固定。現地で確かめたら corridors.json に移して high にする」。

**大きいのは `legs[].text`（案内文）と `shots[]`（どのパノラマをどの向きで見たかの記録）で、幾何データではありません。**
構造は `corridors.json` の上位互換で、次のキーが増えています（全27キー）:

| キー | 型 | 意味 |
|---|---|---|
| `from_name` / `to_name` | string | 起終点の表示名（slug を引かずに済む） |
| `auto` | bool | 全件 `true` |
| `text_source` | string | 全件 `"streetview+codex+claude"` |
| `indoor` | object \| null | 屋内接続。`{"indoor_from": {"facility","floor","source"}}` や `{"indoor_to": {"facility","entrance","entrance_floor"}}`。**`null` でないものが 32 区間**。`facility` は `places.json` の slug（`azabudai-hills` など） |
| `from_level` / `to_level` | float | 階（0.0 = 地上、負値 = 地下） |
| `level_runs` / `level_changes` / `levels_passed` | array | 階の連続区間・階が変わる地点・通った階の一覧 |
| `level_summary` | string | 例 `"1階だけ（上下なし）"` |
| `underground_m` | int | 地下を歩く距離（m）。**0 より大きいものが 21 区間** |
| `unknowns` | array[string] | 分からなかったこと（空で埋めず明記してある） |
| `shots` | array[object] | 根拠写真。`panoid` / `yaw` / `fov` / `date`（撮影年月）/ `pano_dist_m` / `score` / `surface` / `outdoor` / `level_n` / `level_why` ほか18キー。**画像ファイルそのものは含めていません**（`file` にファイル名だけ残っています） |

`legs[]` も拡張（13キー）: `text` / `landmark` / `side` / **`turn`**（`left`/`right`/`null`）/
**`check`**（「ここでこれが見えるはず」という確認文）/ `source`（`実写` など）/ **`at_m`**（起点から何m）/
`lat` / `lng` / `level` / `level_ja` / `level_n` / **`underground`**(bool)。

`covered` は `corridors.json では bool` ですが、こちらは **`"partial"` という文字列も入ります**。型が違うので注意。

### 3.7 `nodes.json` — 907,158 バイト・**1,535 件**

`{"town", "nodes": [...]}`。種別: `crossing` 1,352 / `station_exit` 81 / `vertical` 49 /
`elevator` 28 / `toilet` 25。

キーは全34種で、`kind` によって埋まるものが違います:
共通 — `slug` / `name` / `aliases` / `kind` / `lat` / `lng` / `sources` / `confidence` / `notes` / `level`
`crossing` — `tactile`（点字ブロック）/ `audio_signal`（音響信号）
`station_exit` — `to_ground` / `see`（出てすぐ何が見えるか。**ほぼ `null`＝未調査**）/ `connects`（array[slug]・**接続している横断歩道。ここが歩行グラフのエッジになる**）
`vertical` — `vert` / `step_count` / `handrail` / `conveying` / `level_from` / `level_to` / `levels` / `level_n`
`elevator` — `access` / `wheelchair` / `wheelchair_source` / `indoor` / `operator`
`toilet` — `unisex` / `ostomate`（オストメイト）/ `changing_table` / `fee` / `opening_hours` / `wheelchair` / `description`

`confidence` はほぼ `low`（OSM から機械で起こしただけ）。

### 3.8 `osm_landmarks.json` — 1,419,099 バイト・**8,808 件**

`{"town", "source": "OSM via Overpass", "count": 8808, "landmarks": [...]}`（`count` は正しい）。
`landmarks[]`（6キー）: `name` / `kind`（OSM の `key=value` をそのまま。例 `highway=crossing`）/
`lat` / `lng` / `osm`（`node/31296943` 等）/ `ref`。

種別の上位: `highway=crossing` 1,352 / `building=yes` 1,172 / `amenity=restaurant` 817 /
`highway=steps` 542 / `other` 467 / `highway=traffic_signals` 335 / `amenity=pub` 230 /
`amenity=cafe` 203 / `shop=convenience` 151 / `tourism=information` 145 / `highway=secondary` 144 /
`amenity=fast_food` 134 / `highway=bus_stop` 130 / `office=company` 113 / `amenity=place_of_worship` 111。

**`highway=crossing` 1,352 件は `nodes.json` の `crossing` 1,352 件と同じ母集団**です（二重に数えないこと）。

### 3.9 `survey_crossings.json` — 221,300 バイト・**373 件**

`{"town", "source": "streetview + codex vision", "note", "crossings": {<"node/<osm id>">: {...}}}`。
`note` 原文: 「機械が写真を読んだだけの値。人が調べた台帳(nodes/places/corridors)とは別に置く。
**`unclear` は『写真では分からない』であって『無い』ではない**」。

各レコード（13キー）: `osm` / `lat` / `lng` / `name`（**ほぼ `null`**）/ `at`（調査日・例 `"2026-11-28"`）/
`panoid` / `date`（パノラマの撮影年月・`null` 多数）/ `yaw` / `pano_dist_m` / `confidence`（全件 `low`）/
`source` / `error` / **`read`**（object）。

**実地調査の中身は `read` の中にネストしています**（トップレベルに `signal` や `tactile` は無く、
そこを直接引くと全件 `None` になります）:

| `read` のキー | 値 |
|---|---|
| `tactile_paving` | 点字ブロック。`yes` / `no` / `unclear` |
| `crosswalk_marking` | 白線。`yes` / `no` / `unclear` |
| `audio_signal` | 音響信号。`yes` / `no` / `unclear` |
| `signal` | 信号機。`yes` / `no` / `unclear` |
| `curb_ramp` | 歩道の切り下げ。`yes` / `no` / `unclear` |
| `note` | 読めた/読めなかったことの文 |

### 3.10 `town.json` — 1,577 バイト

街の設定1件。`center` `{"lat": 35.6626, "lng": 139.7414}` / `slug: "azabudai"` / `name: "麻布台ヒルズ"` /
`radius_m: 1500` / `default_origin: "osm-station_exit-389635162"` / `plateau: true` /
`indoor_venues: ["azabudai-hills"]` / `hikagemichi_api`（いま動いている Lambda Function URL）/
地図の色・例の質問文など表示用の設定。`ledger` と `resolver_hints` は**空の object**（まだ埋めていない）。

---

## 4. `shade/` — 影の計算の参照実装

| ファイル | 中身 |
|---|---|
| `lambda_app.py` | いま AWS Lambda Function URL で動いているもの（`GET /v1/health`, `GET /v1/courses?lat=&lon=&at=`）。**依存ライブラリなし・標準ライブラリのみ**。`courses.json` と `buildings_plateau.json` を同じディレクトリから読む |
| `fetch_plateau.py` | PLATEAU LOD2 の MVT タイルから建物を取る。`mapbox_vector_tile` のみ外部依存 |
| `plateau_bbox.json` | 上に渡す bbox と、それで取れた棟数 |

### アルゴリズム（`lambda_app.py`）

1. `solar_position(when_utc, lat, lon)` — NOAA 簡易式で `(高度 deg, 方位 deg: 北0・東90)`。大気差は入れていない。
2. `densify(poly, step_m=25.0)` — polyline を約 25m 間隔に打ち直す（静的な `courses.json` 側は 10m）。
3. `in_shade(lat, lon, alt, az)` — その点から**太陽の方位へ** 5m 刻みで **260m まで**光線を伸ばし、
   各位置が建物の輪郭の内側（`_point_in_poly`）かつ `height_m ≥ 距離 × tan(高度)` なら影。
   **`alt <= 0.5°` なら無条件で影**（日の出前・日没後は全面日陰とみなす）。
4. 歩道の幅 — 中心線と、**進行方向に垂直な左右 5m** の3点を見て、1つでも影なら「影側を選べる」とみなす。
5. 空間索引 — `CELL = 0.001 度`（緯度約111m・経度約90m）のセルに建物を bbox で登録。
   **79,998 棟で1リクエスト約1秒**。総当たりだと分単位になる。

### 建物データ（repo には入れていない）

```sh
# plateau_bbox.json の bbox をそのまま渡す（south,west,north,east の順）
python3 -I fetch_plateau.py --bbox 35.647044,139.723766,35.673247,139.756191 -o buildings_plateau.json
```

- タイル: `https://indigo-lab.github.io/plateau-lod2-mvt/{z}/{x}/{y}.pbf`、source-layer `bldg`、
  属性 **`z` が実測高さ(m)**、**maxzoom 16**（Z=16 固定で取る）。
- 出力: `{"source", "bbox", "zoom", "tiles_fetched", "buildings": [{"footprint": [[lat,lon],...], "height_m": float}]}`。
  **footprint も [緯度, 経度] の順**。外周リングのみ（影の判定に穴は要らない）。
- 2026-11-29 の実測: **79,998 棟 / 16,439,556 バイト / 高さ 最小 5.0m・中央値 18.6m・最大 333.4m**
  （最大は東京タワー 333m）。`--min-height` の既定 3.0m 未満は捨てている。
