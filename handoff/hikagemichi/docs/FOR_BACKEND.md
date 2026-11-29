# FOR_BACKEND — バックエンド担当への申し送り

ヒカゲミチ（iOS アプリ）側 → `links-b/ec2-backend` 側へ。2026-11-29。

**合意事項**: ルート検索・ルート案内のアルゴリズムは `ec2-backend` に任せます。
こちらは**データと、その意味と、使い方**を出します。この repo がそれです。

---

## 1. こちらが呼びたいエンドポイント

`~/links-hackathon/ec2-backend/docs/api.md` を読んで、使う4本を確定しました。

### 1-1. `GET /v1/routes/walking` — 本命

```http
GET /v1/routes/walking?from_lat=35.662628&from_lon=139.741313&to_lat=35.658564&to_lon=139.745440&profile=shade&slot=20261129T063000Z
```

- 既定は `profile=walking`（`slot` を付けると `400 invalid_walking_profile`）。
  **こちらは `profile=shade` を使います。** `profile=shade_wind` は今回は使いません（風は体感と結びつけにくい）。
- `slot` は `GET /v1/snapshots` の一覧から取る。**省略すると最新の有効フレーム**。
  比較の中では**全脚で同じ slot を使う**（api.md の「The same slot applies to the entire comparison」）。
- 返りは `application/geo+json` の FeatureCollection・単一 `LineString`。**座標は経度,緯度の順**。
  `properties` に `distance_m` / `estimated_duration_s`（1.3 m/s）/ `start_snap_m` / `end_snap_m`、
  環境プロファイルではさらに `properties.environment` が付く。
- 制約でこちらが効くもの:
  - **環境プロファイルは直線距離 1.5 km まで**（通常の walking は 12 km）。
    こちらのコースは1本 3.3〜3.5 km のループなので、**必ずスポット間で分割して呼びます**（下の 3-1）。
  - 端点のスナップは各端 **150m まで**。
  - **環境ルートは1ホストで同時1本**。busy は `503 walking_route_busy` + 遅延指示。
    こちらは**スポット間を順番に（直列で）**引きます。並列で投げません。
  - credit: 通常 walking 12 + サンプルしたソースブロック分。
- こちらが読む `environment` のフィールド: `selection_state` / `objectives_compared` /
  `metrics.coverage_fraction` / `metrics` の `mean direct solar` と
  **`fraction of valid daylight samples ≤ 50 W/m²`**（これを「日陰っぽさ」の表示に使います）/
  `shortest_distance_m` / `selected_alternative` / `sun_elevation_deg` / `daylight`。

### 1-2. `GET /v1/snapshots` — 先に1回

```http
GET /v1/snapshots
```

48スロット（30分刻み・UTC 降順）の一覧と、`layers`（`uv` %, `wind` mm/s, `solar` W/m²）・
`cell_m: 1` ・`origin_m` ・`raster_shape` ・`crs: tokyo-local-mercator-v1` が返る。
**アプリ起動時に1回引いて slot を固定**し、以降の全リクエストでその slot を使い回します。
`503 snapshot_catalog_unavailable` のときは「データが古い/取れない」という状態をそのまま画面に出します
（0 で埋めません）。

### 1-3. `GET /v1/places/search` — スポット名の解決

```http
GET /v1/places/search?q=%E5%A2%97%E4%B8%8A%E5%AF%BA&limit=8&lat=35.6626&lon=139.7414
```

`q` は 2〜80 文字、`limit` 1〜20（既定8）、`lat`/`lon` は**2つ揃えて**送ると近い順にバイアスがかかる。
返りは GeoJSON FeatureCollection（`source` に `extract` / `snapshot_date` / `license`、
feature の `id` は OSM の種別+ID、`properties` に `name` / `category` / `osm_type` / `osm_id`、
近傍クエリなら `distance_m`）。
**way / relation は代表点が返るので、入口は別の場所になり得ます**（api.md 明記）。
→ だから `azabudai/entrances_derived.json` を渡しています（下の 3-3）。

### 1-4. `GET /v1/samples` — 線の上の点を測る

```http
GET /v1/samples?points=139.741313%2C35.662628%3B139.745440%2C35.658564&slot=20261129T063000Z
```

1〜16点、**`points` は `lon,lat` のペアを `;` 区切り**（←ここが座標順の事故ポイント）。
返りは `coordinate` / `cell_center_wgs84` / `row` / `col` / `sun_elevation_deg` /
`uv_percent` / `direct_solar_w_m2` / `vertical_wind_mm_s`。
**3つのレイヤ値だけが nullable**。null は「欠測」、0 は「本当に0」として別に表示します
（api.md: "Use JSON null as missing and show valid zero values separately"）。

> **座標順の再掲**: こちらの `polyline` は **[緯度, 経度]**、`spots` は `lat`/`lon`、
> `azabudai/*.json` は `lat`/**`lng`**。`/v1/samples` の `points` は **`lon,lat`**。
> **入れ替え忘れで (139.7, 35.6) を緯度139.7°として解釈すると、点が日本から太平洋へ飛びます。**
> `/v1/routes/walking` はパラメータ名が `from_lat`/`from_lon` なので安全側です。

---

## 2. いまつながっていない理由と、ほしいもの4点

結論: **こちらのコードは書けていますが、1リクエストも通せていません。** 理由は認証と経路で、
API の使い方ではありません。`regional-api.test` は private CA と `.test` の予約 DNS 名で、
mTLS のクライアント証明書が要るためです（api.md「Connection and client authentication」）。

いただきたいものは次の4点です。

| # | ほしいもの | 何に使うか | 無いとどうなるか |
|---|---|---|---|
| 1 | **クライアント証明書 + 秘密鍵（`.p12` 形式、インポートパスワード付き）** | TLS ハンドシェイクで ALB に出す。iOS は Keychain に入れて `URLSession` の `NSURLAuthenticationMethodClientCertificate` チャレンジに `URLCredential(identity:)` で返す | ハンドシェイクで切られる。**HTTP レスポンスが無いので `403` も見えません** |
| 2 | **私設ルート CA（サーバ証明書を検証するための PEM / DER）** | `regional-api.test` のサーバ証明書チェーンの検証。ATS は有効のまま使いたい | サーバ証明書が untrusted で接続不可 |
| 3 | **`regional-api.test` の解決先（ALB の DNS 名）** | iOS 側は DNS で引けないので、`.test` を ALB に向ける解決を用意する必要があります。CLI 検証は `curl --connect-to "regional-api.test:443:${ALB_DNS}:443"` で回避できます | 名前解決できない |
| 4 | **送信元 IP `148.109.10.78` を edge の許可リストに追加** | いまの作業・デモ回線のグローバル IP。api.md の「The device must use an egress address permitted by the edge allowlist」のため | WAF/edge で弾かれる（`403`、またはハンドシェイク段階で切断） |

### 配り方の希望: **構成プロファイル（`.mobileconfig`）の OTA 配信が確実です**

iOS **実機**に入れるので、手でのインポートは詰まりやすいです（特に 1 と 2）。

- `.mobileconfig` 1枚に **(a) ルート CA、(b) その CA の完全信頼設定、(c) クライアント証明書の
  PKCS#12（`.p12`）** をまとめ、HTTPS で配布 → Safari で開いて「設定 > プロファイルがダウンロード
  されました」からインストール、の形が一番確実です。
- 手で入れる場合、**ルート CA は入れただけでは効きません**。
  iOS の `設定 > 一般 > 情報 > 証明書信頼設定` で**明示的に「完全な信頼」を ON にする手順が別に必要**です
  （api.md: "With a manually installed root, enable full trust in iOS Certificate Trust Settings"）。
  これを飛ばすと「CA は入れたのに繋がらない」で時間が溶けます。構成プロファイルならここも一括で設定できます。
- `.p12` のインポートパスワードは**別経路**（この repo やチャットのログに残らない形）で渡してください。
  **この repo には証明書・鍵・トークンを1件も入れていません。そちらも入れないでください。**

CLI での最初の疎通確認はこの形でやります:

```sh
curl --fail-with-body --cacert "$SERVER_CA" --cert "$CLIENT_CERT" --key "$CLIENT_KEY" \
  --connect-to "regional-api.test:443:${ALB_DNS}:443" \
  'https://regional-api.test/v1/snapshots'
```

---

## 3. こちらのデータをどう使ってほしいか

### 3-1. コースは「スポット間を1脚ずつ `profile=shade` で引いて、ループを組み直す」

`courses/courses.json` の `polyline` は **Valhalla(OSM) の歩行者経路で引いた、こちら側の既成品**です。
そちらの `/v1/routes/walking` に置き換えてもらう前提で渡しています。

- 環境プロファイルは**直線距離 1.5 km まで**なので、ループ全体（3.3〜3.5 km）を1発で投げられません。
  **`spots[]` を順番に `from` / `to` のペアにして1脚ずつ引き、返ってきた LineString を連結してループを作り直す**
  のが正しい使い方です。c1 なら 中央広場→東京タワー→芝公園→増上寺→中央広場 の **4脚**。
  c4 は spots が4件なので **3脚**。全4コースで **合計 15 脚**です。
- 各脚の `properties.distance_m` を足せば新しい総距離、`estimated_duration_s` を足せば所要。
  **こちらの `duration_min` は「徒歩1分=80m」換算**（不動産の公正競争規約と同じ）で、
  そちらの 1.3 m/s とは別物です。どちらを出すかはそろえたいので、**そちらの値に寄せる想定**でいます。
  参考に Valhalla 自身の推定（横断待ちを重く見る）も `duration_min_valhalla` に入れてあります（53〜58分）。
- 環境ルートは**同時1本**なので、15脚は**直列**で引きます。1脚あたり 12 credit + ブロック分。
- 発着点は全コース `35.6626, 139.7414`（麻布台ヒルズ中央広場）に固定です。会場がそこなので動かしません。
  `polyline` の始点・終点は `[35.662628, 139.741313]` で、**Valhalla がスナップした実際の歩道上の点**です。
  端点を渡すならこちらを使ってください（`spots[0]` の `35.6626, 139.7414` は広場の中心で、スナップ後の点とは 8.5m ずれます）。

### 3-2. `places.json` を place 検索の種にする

`azabudai/places.json` の **165 件**（うち**手入力で足した 12 件**）は、`/v1/places/search` の
OSM インデックスに**無いか、名前が合わない**ものを含みます。

- 手入力の 12 件は `sources` が `"手入力 2026-11-29（OSM の名前つきの点と公式サイトの位置。現地未確認）"` で引けます。
- `aliases` に通称が入っているので、**検索の別名辞書として使えます**（例: 麻布台ヒルズの各棟、駅出口の番号表記）。
- `kind` は **OSM 由来が英語・手入力が日本語で混在**しています（`public` / `store` / `station` …と
  `複合施設` / `寺社` / `公園` …）。正規化はしていないので、そちらで使うなら**マッピング表が必要**です。
- **`places.json` のトップレベル `count` は 77 で、実際の件数 165 と合っていません**（残骸）。
  `len(places)` を使ってください。
- `confidence` は `low` 150 / `medium` 12 / `null` 3 で、**`high` は1件もありません＝全件が現地未確認**です。
  「公式サイトに書いてある」までで、人が歩いて確かめた地点はまだありません。

### 3-3. `corridors` と `entrances_derived` で屋内・地下を歩行グラフに繋げる — ここが一番効きます

**麻布台ヒルズは地下通路が実質の日陰ルートです。** 1 m ラスタは屋内・地下を区別しないので、
`/v1/routes/walking` の OSM 歩行グラフだけだと、
**雨にも日差しにも当たらない最良の経路が、そもそも候補に出てきません**。
api.md も自分でそう書いています（"Graph vertices do not include elevation or sidewalk level,
so a bridge, tunnel, indoor path or elevated walk can differ materially from the raster"）。

渡しているもの:

| データ | 件数 | どう繋ぐか |
|---|---|---|
| `azabudai/corridors.json` | **10 区間**（人が書いた） | `from` / `to` が `places.json` / `nodes.json` の slug。`distance_m` / `minutes` / `covered`（屋根の有無）/ `level`（`"B2F→B1F"` 等）/ `barrier_free` 付き。**これをそのまま歩行グラフのエッジとして足せます**。`legs[]` に `lat`/`lng` 付きの案内文があるので線も引けます |
| `azabudai/corridors_auto.json` | **50 区間**（機械が Street View から起こした・`confidence` は全件 `low`） | 同じ構造 + `underground_m`（**0 より大きいものが 21 区間**）/ `indoor`（**`null` でないものが 32 区間**・`facility` が接続先の施設 slug）/ `from_level` `to_level` `levels_passed` |
| `azabudai/entrances_derived.json` | **89 施設 / 232 レコード** | 建物と屋外グラフの**接続点**。`canopy`（庇＝雨に濡れない）/ `step`（段差）/ `auto_door` / `tactile` 付き |
| `azabudai/nodes.json` | **1,535 件** | `station_exit` 81 件の `connects` が**接続している横断歩道の slug 配列**＝そのままエッジ。`vertical` 49 / `elevator` 28 は階をまたぐエッジ |
| `azabudai/survey_crossings.json` | **373 件** | 横断歩道の `read.tactile_paving` / `audio_signal` / `curb_ramp`。コスト関数に足せます |

**具体例** — `corridors.json` の `kamiyacho-5-to-mori-jp-tower`:
日比谷線 神谷町駅 B2F ホーム →（中目黒寄りの端のエレベーター）→ B1F 西改札 → 5番出口の地下通路 →
麻布台ヒルズ B1F → 森JPタワー。`distance_m: 600` / `minutes: 8` / **`covered: true`** / **`barrier_free: true`**。
`hazards` に「**北千住寄りの改札からは麻布台ヒルズへ行けない**」が入っています。
**この1本があるかないかで案内の質が変わります。** 地上を 600m 歩くルートとは別物です。

実装の提案: `covered: true` または `underground_m > 0` のエッジは
**`profile=shade` のスコアで solar penalty = 0 として扱う**（直達日射が構造的に 0 なので）。
ラスタのサンプリングは屋内を知らないので、ここだけはグラフ側の属性で上書きしてもらう必要があります。

### 3-4. その他のデータの用途

- `azabudai/shops_index.json`（**461 件 / 17施設**）— 「館内のどこへ行くか」の最終目的地。
  **`lat`/`lng` は施設の代表座標で店ごとの実測ではありません**（同じ施設の店は同じ座標）。
  ルーティングの終点には `entrances_derived.json` の入口を使ってください。
- `azabudai/osm_landmarks.json`（**8,808 件**）— 「◯◯を左手に」の目印。
  **`highway=crossing` 1,352 件は `nodes.json` の crossing と同じ母集団**なので二重に数えないこと。
- `azabudai/facilities.json`（**64 件**）— どの place に構内図があるかの索引。構内図そのものは含めていません。
- `shade/lambda_app.py` + `shade/fetch_plateau.py` + `shade/plateau_bbox.json` —
  こちらが今まで日陰をどう解いていたかの参照実装。**そちらの 1 m ラスタに置き換わる想定**ですが、
  **PLATEAU LOD2 で 79,998 棟・1リクエスト約1秒**という実測値は、そちらの `/v1/plateau/buildings` の
  レスポンスサイズ見積りの材料になると思います。bbox は `35.647044,139.723766,35.673247,139.756191`
  （**south,west,north,east**）で、取れた建物は 16,439,556 バイトでした。

---

## 4. 引き継ぐときに落としやすい点（ここだけでも読んでください）

### 4-1. `selection_state` が `compared` 以外のときに日陰率を 0% と表示しない

`environment.selection_state` は `compared` / `no_daylight` / `insufficient_data` /
`no_comparable_alternative` / `sample_budget_exceeded` の5状態です。
**`compared` 以外は「比較できなかった」であって「日陰が 0%」ではありません。**
`metrics` は null になることもあります（"`metrics` can be null when the baseline exceeds the sampling budget"）。
**null を 0 に落とすと、データが取れていないコースが「日なたのコース」として一番下に並びます。**
`no_daylight`（夜）は「日陰率 100%」でも「0%」でもなく、**日陰という指標が成立しない**状態として
別の文言を出してください。

### 4-2. `coverage_fraction` が低いときは率を出さない

`metrics.coverage_fraction` はレイヤごとの有効サンプル率です。api.md は
**各目的について「最短ルートと比較する全候補が 80% 以上の有効サンプル」**を要求しています。
これを下回る脚は**率を表示せず、「この区間はデータが足りません」と出す**のが正しい扱いです。
平均値は有効観測だけで計算されるので、**カバレッジが 30% の脚の平均値は、見た目は同じ精度の数字に見えます**。
数字と一緒に必ずカバレッジを持ち回してください。

### 4-3. 「日陰」ではなく「直達日射が少ない（雲の減衰を含む）」が原意

`direct_solar_w_m2` が小さいのは、**建物の影のせいか、雲のせいか、区別できません**。
api.md も明記しています（"Low direct sunlight can come from buildings or clouds"）。

- UI の文言は「**日陰**」で構いませんが（アプリ名がヒカゲミチなので）、
  **指標の説明としては「直達日射が少ない（modeled direct solar exposure が低い）」が正**で、
  どこかに一行添えてください。
- 昼夜の区別は **`sun_elevation_deg` の符号**で見ます（`daylight` フラグもある）。
- **絶対的な UV 量・路面温度・水平風・体感を測るものではありません**。
  「安全」「涼しい」と言い切らないこと。api.md が繰り返し注意している点です。
- こちらの `courses.json` の `shade_ratio` は**建物の遮蔽だけで計算した幾何的な値**で、**雲は入っていません**。
  そちらの `direct_solar` 由来の値とは**定義が違うので、同じ画面に並べるなら別のラベルが必要**です。

### 4-4. その他、こちら側のデータの注意

- **`courses.json` の `shade_ratio` は OSM の建物高さ版、動いている Lambda の `shade_ratio_now` は
  PLATEAU LOD2 版で、別の値です。** `courses/GENERATION_NOTES.md` の「PLATEAU は使っていない」は
  生成時点の記述です（その後 Lambda 側を差し替えました）。
- **`shade_ratio` は街路樹を入れていないので過小評価側**です。実際の日陰はこれより多いです。
- **写真が1件 `null`**（c2 の東京エディション虎ノ門）。プレースホルダは出す側で用意してください。
- `azabudai/*.json` の座標キーは **`lng`**。`lon` で引くと**黙って `None`** になります。
- `azabudai/corridors.json` の `covered` は bool ですが、`corridors_auto.json` は **`"partial"` という文字列も入る**。
  型が違います。
- `survey_crossings.json` の調査結果は**トップレベルではなく `read` の中**にネストしています。
  `signal` や `tactile` をトップレベルで引くと**全 373 件が `None`** になります（実際にやりました）。
- `survey_crossings.json` の `unclear` は「**写真では分からない**」であって「**無い**」ではありません。
  `unclear` を `no` に丸めると、点字ブロックのある横断歩道を「無い」ことにします。
- `azabudai/` の台帳は **`confidence` がほぼ `low`＝現地未確認**です。`entrances_derived.json` の
  `sv_date` には 2016-06 のような**古い Street View**もあります。確度を伴って扱ってください。

### 4-5. 太陽位置を自分で計算するなら

**方位角の式の分母は `cos(緯度) × sin(天頂角)`** です。`cos(天頂角)` と書いても
**高度の方は正しい値が出続けるので、高度だけ見ていると気づけません**。
症状は「方位が一日中 180° に固定」。移植したら**全時刻で方位が同じ値になっていないか**を必ず見てください。

検算用（2026-11-29・麻布台 35.6626N, 139.7414E・JST）:

| 時刻 | 高度 | 方位（北=0） |
|---|---|---|
| 11:29（南中） | **32.88°** | 179.95° |
| 13:00 | 28.96° | 204.23° |
| **15:30（発表）** | **9.34°** | **234.91°** |

15:30 の値は**こちらと `llmmap` 側の独立した実装2本で一致**しています（9.34°/234.91° と 9.3°/235°）。
**15:30 は太陽高度が 10° を切るので、麻布台はほぼ全面が日陰になります。**
デモで日陰率が高く出るのは正常です。

---

## 5. 連絡

このデータについての質問は、ヒカゲミチ（iOS）側へ。
`courses/GENERATION_NOTES.md` に生成手順と踏んだ罠（Overpass の使えるホスト、太陽方位の分母、
`pageimages` のリダイレクト）が全部書いてあります。
