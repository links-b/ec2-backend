# hikagemichi-data — ヒカゲミチ（クライアント側）のデータ一式

LINKS: POWER of DATA x DATA 2026 ハッカソン（2026-11-29・発表 15:30）チーム **ヒカゲミチ**。

このリポジトリは **iOS アプリ「ヒカゲミチ」側が持っているデータを、バックエンド担当（`links-b/ec2-backend`）が
そのまま取り込める形で渡すためのもの**です。ルート検索・ルート案内のアルゴリズムは `ec2-backend` 側に任せます。
ここに入っているのは **データと、その意味（スキーマ）と、使い方の説明**だけで、アルゴリズムの実装はありません。

- **先に読むのは [`docs/FOR_BACKEND.md`](docs/FOR_BACKEND.md)**（申し送り。欲しいもの4点・使い方・落としやすい点）
- キーと型と件数は [`docs/SCHEMA.md`](docs/SCHEMA.md)
- 日陰率の作り方と限界は [`courses/GENERATION_NOTES.md`](courses/GENERATION_NOTES.md)（生成時の README をそのまま）

データのスナップショットは **2026-11-29 10:27 JST** 時点。`azabudai/` の元の台帳は同時刻に別作業で編集中だったので、
この repo のコピーがこの時刻の確定値です（元を後から読むと件数が増えている可能性があります）。

---

## 最重要：座標の順序を間違えると日本から出ていきます

| どこ | 順序 | 例 |
|---|---|---|
| `courses/courses.json` の `polyline` の各点 | **[緯度, 経度]** | `[35.662628, 139.741313]` |
| `courses/courses.json` の `spots[]` | `lat` / `lon` | `lat: 35.6626, lon: 139.7414` |
| `azabudai/*.json` の地点 | `lat` / **`lng`**（`lon` ではなく **`lng`**） | `lat: 35.6671487, lng: 139.7397046` |
| `shade/plateau_bbox.json` の bbox | **south, west, north, east**（緯度が先） | `[35.647044, 139.723766, 35.673247, 139.756191]` |
| GeoJSON / `ec2-backend` の API | **経度, 緯度** | `[139.741313, 35.662628]` |
| `ec2-backend` の bbox | **west, south, east, north**（経度が先） | — |

> **`polyline` と `spots` は [緯度, 経度] の順です。GeoJSON は経度,緯度の順なので、
> `GET /v1/routes/walking` や `GET /v1/samples` に渡すときは必ず入れ替えてください。**
> **ここを間違えると (139.7, 35.6) が緯度139.7°・経度35.6°と解釈され、座標が日本から太平洋のどこかへ飛びます。**
> `/v1/routes/walking` は `from_lat` / `from_lon` と名前が付いているので安全ですが、
> `/v1/samples` の `points` は **`lon,lat`** のペアを `;` 区切りで渡す形なので、ここが一番危ないです。
> `azabudai/` 側はキーが `lng` なので、`lon` で引くと **黙って `None` が入ります**（0 にもなりません）。

---

## ファイル一覧

| パス | 中身 | 件数（実際に開いて数えた値） | 出典 | ライセンス |
|---|---|---|---|---|
| `courses/courses.json` | 麻布台ヒルズ発着の散歩コース4本（polyline・スポット・日陰率） | コース **4**本／polyline 点数 c1=212, c2=217, c3=198, c4=182／スポット行 計 **19**（起点・終点込み） | Valhalla(OSM) 歩行者経路 + 自前の日陰計算 | ODbL（OSM 由来） |
| `courses/GENERATION_NOTES.md` | 上の生成手順・太陽位置・限界・踏んだ罠 | — | 自作 | — |
| `photos/photos.json` | スポット写真11枚の S3 URL とクレジット（**画像の実体は入れていない**） | **11** 件 | Wikimedia Commons | 個別（下表） |
| `photos/credits_legacy.json` | 旧ファイル名での credits（**使わない。下の注意参照**） | 10 件 | Wikimedia Commons | 個別 |
| `azabudai/places.json` | 麻布台まわりの見どころ・施設の台帳 | **165** 件（うち手入力で足したのが **12** 件） | OSM + 公式サイト + 手入力 | ODbL + 自作 |
| `azabudai/shops_index.json` | 麻布台ヒルズほか館内の店舗・窓口 | **461** 件（17施設） | 各施設の公式サイト・公式フロアマップ | 各施設 |
| `azabudai/facilities.json` | place slug → 構内図のある館 の対応 | **64** 件 | 自作 | — |
| `azabudai/entrances_derived.json` | 建物の出入口（歩道側の地点） | **89** 施設 / **232** レコード | Street View を機械が読んだ値 | — |
| `azabudai/corridors.json` | 人が書いた区間の道案内（屋内・地下を含む） | **10** 区間 | 公式フロアマップ・公式アクセス + 人の記述 | 自作 |
| `azabudai/corridors_auto.json` | 機械が Street View から起こした区間（865KB） | **50** 区間 / leg **403** / shot **795**（うち地下を通るもの 21・屋内接続のあるもの 32） | Street View + 機械読み | — |
| `azabudai/nodes.json` | 横断歩道・駅出口・縦移動・エレベーター・トイレの点 | **1,535** 件（crossing 1,352 / station_exit 81 / vertical 49 / elevator 28 / toilet 25） | OSM | ODbL |
| `azabudai/osm_landmarks.json` | OSM の名前つきの点（目印の素） | **8,808** 件 | OSM via Overpass | ODbL |
| `azabudai/survey_crossings.json` | 横断歩道の実地調査（点字ブロック・音響信号・白線） | **373** 件 | Street View + 機械読み（**現地未確認**） | — |
| `azabudai/town.json` | 街の設定（中心・半径1500m・既定の起点） | 1 件 | 自作 | — |
| `shade/lambda_app.py` | いま AWS Lambda で動いている日陰計算の参照実装 | — | 自作 | — |
| `shade/fetch_plateau.py` | PLATEAU LOD2 から建物（実測高さ）を取るスクリプト | — | 自作 | — |
| `shade/plateau_bbox.json` | 上のスクリプトに渡す bbox と、それで取れた棟数 | 建物 **79,998** 棟 | 国交省 Project PLATEAU 東京23区 LOD2 | PLATEAU 利用規約 |

**入れていないもの（意図的）**

- **建物データの実体**（`buildings_plateau.json`・16,439,556 バイト／79,998 棟）。repo を太らせないため。
  `shade/fetch_plateau.py` に `shade/plateau_bbox.json` の bbox を渡せば同じものが再現できます。
- **写真の実体**（11枚・計 5,378,704 バイト（約 5.4 MB））。すでに S3 で公開済みなので URL だけ入れています。
  `https://hikagemichi-assets-477797644669.s3.ap-northeast-1.amazonaws.com/photos/<ファイル名>`
  11本すべて HTTP 206（range GET）で実際に取得できることを 2026-11-29 に確認しました。
- 証明書・秘密鍵・トークン・`.env`・`credentials/`・`.secrets/` は**1件も入っていません**。

### 写真の注意（2点）

1. **スポット1件だけ写真がありません。** c2 の「東京エディション虎ノ門（神谷町トラストタワー）」は
   `photo: null` です。ja.wikipedia の `pageimages` がリダイレクト先（東京ワールドゲート）のロゴ SVG を
   返してしまい、正しい写真が取れなかったため、無理に埋めずに `null` にしてあります。
   **`null` を「写真なし」のプレースホルダに置き換えるのはクライアント側の仕事**で、0 や空文字では埋めていません。
2. `photos/credits_legacy.json` は**旧ファイル名の古い組**（`azabudai.jpg` `mohri.jpg` `sakurazaka.jpg`
   `nishikubo.jpg` `atago.jpg` `nhk-museum.jpg` など10件）です。`courses.json` の `spots[].photo` が指すのは
   `-` 入りの新しい名前（`azabudai-hills.jpg` `mohri-garden.jpg` `atago-jinja.jpg` …）なので、
   **正は `photos/photos.json`（11件）**。履歴として残しているだけで、参照しないでください。

---

## ライセンスとクレジット（アプリ・API のどこかに必ず出す）

```
© OpenStreetMap contributors (ODbL)
国土交通省 Project PLATEAU 東京23区 2022 LOD2 建築物（加工済み）
LINKS:POWER of DATA x DATA 2026ハッカソンイベント
写真: Wikimedia Commons（下表の通り作者ごとに表示）
```

`courses.json` の `attribution` フィールドにも同じ主旨の文字列が入っています
（`© OpenStreetMap contributors / PLATEAU 2022 東京23区 / LINKS:POWER of DATA x DATA 2026ハッカソンイベント`）。
**`LINKS:POWER of DATA x DATA 2026ハッカソンイベント` の表示は運営の必須条件**です。

### 写真11枚のライセンス一覧（CC BY / CC BY-SA は作者名の表示が義務）

| ファイル | 被写体 | 作者 | ライセンス | Commons |
|---|---|---|---|---|
| `azabudai-hills.jpg` | 麻布台ヒルズ 中央広場 | Supanut Arunoprayote | **CC BY 4.0** | `Azabudai_Hills_Garden_Plaza_A_and_B_20241021.jpg` |
| `tokyo-tower.jpg` | 東京タワー | Mont Blank rich | CC0 | `日本電波塔（東京タワー）.jpg` |
| `shiba-park.jpg` | 芝公園4号地（もみじ谷） | Souka Kinmei | **CC BY 4.0** | `Shiba Park Maple Valley 01.jpg` |
| `zojoji.jpg` | 増上寺 三解脱門 | KENPEI | **CC BY-SA 3.0** | `Zojo-ji_sanmon.jpg` |
| `atago-jinja.jpg` | 愛宕神社（出世の石段） | Kakidai | **CC BY-SA 4.0** | `Atago-jinja.jpg` |
| `toranomon-hills.jpg` | 虎ノ門ヒルズ 森タワー | 稲妻ノ歯鯨 | **CC BY-SA 4.0** | `虎ノ門ヒルズ全景2022.jpg` |
| `keyakizaka.jpg` | 六本木ヒルズ けやき坂 | pocsywe | CC0 | `Christmas on November 10 in Roppongi Hills.jpg` |
| `roppongi-hills.jpg` | 六本木ヒルズ 森タワー | Daderot | CC0 | `Mori_Tower_-_Roppongi,_Tokyo,_Japan_-_DSC06760.JPG` |
| `mohri-garden.jpg` | 毛利庭園 | Wing1990hk | **CC BY 3.0** | `Roppongi_Hills_Mori_Garden_2013.JPG` |
| `azabujuban.jpg` | 麻布十番商店街 | 江戸村のとくぞう | **CC BY-SA 4.0** | `Azabu-Jūban_2018a.jpg` |
| `zenpukuji.jpg` | 善福寺 逆さ銀杏 | Paul O'Leary McCann | CC0 | `Zenpukuji-sakasa-ichou.jpg` |

CC0 が 4枚、CC BY が 3枚、CC BY-SA が 4枚。各ライセンス本文の URL と Commons の解説ページ URL は
`photos/photos.json` の `license_url` / `commons_page` に全件入っています。
`azabudai-hills.jpg` の `author` フィールドは **Commons の記述をそのまま写した長文**（作者本人の要望文つき）です。
表示に使うのは `Supanut Arunoprayote` の部分で構いませんが、原文は改変せず `photos.json` に残しています。

### Google ドライブの限定公開データは1件も含まれていません

イベント運営から Google ドライブで限定公開された資料・データは、**イベント終了後に削除する義務があるため、
この repo には一切入れていません。** ここにあるのは OSM / PLATEAU の公開データ、Wikimedia Commons の写真、
各施設の公式サイトの公開情報、および本人が現地・Street View で起こした自作データだけです。

---

## 日陰率（`shade_ratio`）の要点 — 引き写し

詳細は `courses/GENERATION_NOTES.md`。先方が数字の意味を誤解しないために、要点だけここに写します。

- **でっち上げていません。幾何で解いています。** 太陽位置（NOAA の式）→ polyline を刻む →
  各点から太陽方位へ光線 → 建物の輪郭の内側かつ `高さ ≥ 目の高さ1.5m + 距離 × tan(太陽高度)` なら影。
- **`shade_ratio` は「日陰側の歩道を選んで歩けた割合」**。中心線と進行方向左右 5m の3点のうち
  **1つでも影なら日陰**と数えています。道の真ん中だけの値は `shade_ratio_centerline` に別に入れてあります。
  両者の差（c4 は 24% → 56%）が、そのまま「**どちら側を歩くかの案内で変わる量**」です。
- **街路樹・樹冠の影を入れていません。** 善福寺の大銀杏や芝公園の木立は実際にはもっと日陰を作るので、
  **`shade_ratio` は過小評価側に外れています**（安全側ではなく、控えめ側）。
- **建物の高さタグが付いているのは OSM では全体の約1割**で、残りは 9m 仮定でした。
  仮定を 6m / 9m / 15m に振った感度を `shade_ratio_by_default_height` に同梱しています。
  振れ幅は ±8 ポイント程度で、**コース間の順位は変わりません**。
- 地形（坂の起伏）は見ていません。雲も見ていません（建物の遮蔽だけ）。
- **`courses.json` に入っている日陰率は OSM の建物高さで計算した値**です（`GENERATION_NOTES.md` の
  「PLATEAU は使っていない」はこの時点の記述）。**その後、いま動いている Lambda（`shade/lambda_app.py`）は
  PLATEAU LOD2 の 79,998 棟に差し替わっています**。`shade/lambda_app.py` が実行時に計算して返す
  `shade_ratio_now` が PLATEAU 版で、`courses.json` の静的な `shade_ratio` が OSM 版です。**別の値です。**

### 太陽位置の検算（2026-11-29・麻布台 35.6626N, 139.7414E）

- **南中 11:29 JST・高度 32.88°**（11月末の東京は真夏の 78° に対して 33° しかなく、影が建物高さの約1.55倍まで伸びる）
- 代表時刻 **13:00 JST → 高度 28.96°・方位 204.23°**
- **発表時刻 15:30 JST → 高度 9.34°・方位 234.91°**。
  これは**実装2本（この repo の `shade/lambda_app.py` と、`llmmap` 側の別実装）で独立に出して一致**しています
  （9.34°/234.91° と 9.3°/235°）。高度が10°を切るので、15:30 の麻布台は**ほぼ全面が日陰**になります。
  デモで「日陰率が高すぎる」ように見えたらそれは正しい値です。

太陽方位角の式は**分母を間違えると方位が一日中 180° に固定される**（NOAA の分母は `cos(緯度) × sin(天頂角)`）。
高度だけ見ていると気づけないので、移植したら**方位が全時刻で同じ値になっていないか**を必ず見てください。
