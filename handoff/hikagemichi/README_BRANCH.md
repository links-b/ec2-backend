# ヒカゲミチ → バックエンドへのデータ受け渡し（2026-11-29）

このブランチは **iOS アプリ「ヒカゲミチ」側が持っているデータを、ルート検索・
ルート案内のアルゴリズムを実装する側へ丸ごと渡す**ためのものです。
アルゴリズムの実装は入っていません。**データと、その意味と、使い方**だけです。

まず `docs/FOR_BACKEND.md` を読んでください。そこに「何をどう使ってほしいか」と
「こちらが呼びたいエンドポイント」「いまつながっていない理由」が書いてあります。
各ファイルのキーと型は `docs/SCHEMA.md`。

## 中身

| パス | 中身 | 件数 |
|---|---|---|
| `courses/courses.json` | 麻布台ヒルズ発着の散歩コース（Valhalla/OSM の歩行者経路） | **4本**（polyline 182〜217点）/ スポット19 |
| `courses/GENERATION_NOTES.md` | 生成の経緯と**限界**（街路樹の影は未モデル＝過小評価側、建物高さタグは約1割） | — |
| `photos/photos.json` | スポット写真のクレジットと S3 の URL | **11件** |
| `photos/images/` | 写真の実体（1024px JPEG） | **11枚** |
| `azabudai/places.json` | 見どころ・施設 | **165件** |
| `azabudai/shops_index.json` | 麻布台ヒルズ館内の店舗 | **461件 / 17施設** |
| `azabudai/facilities.json` | 施設 | 64件 |
| `azabudai/entrances_derived.json` | 出入口 | **89施設 / 232レコード** |
| `azabudai/corridors.json` | 館内・地下の通路（人が書いた） | 10区間 |
| `azabudai/corridors_auto.json` | 同（自動生成・**地下21 / 屋内接続32**） | 50区間 / leg 403 |
| `azabudai/nodes.json` | 横断1,352・駅出口81・上下動線49・EV28・トイレ25 | **1,535件** |
| `azabudai/osm_landmarks.json` | OSM のランドマーク | **8,808件** |
| `azabudai/survey_crossings.json` | 横断歩道の実地調査 | **373件** |
| `azabudai/town.json` | 中心・半径などの設定 | 1件 |
| `shade/lambda_app.py` | いま動いている日陰計算の参照実装（AWS Lambda） | — |
| `shade/fetch_plateau.py` | PLATEAU LOD2 の MVT タイルを復号して建物を取る | — |
| `shade/plateau_bbox.json` | 上で使った bbox（**79,998棟**・高さ 5.0〜333.4m） | — |

PLATEAU の建物の実体（16MB）は入れていません。`fetch_plateau.py` と bbox で再現できます。

## 読む前に知っておくべきこと（ここを外すと黙って壊れます）

- **座標の順序が3通り混在しています。**
  `courses/courses.json` の `polyline` は **[緯度, 経度]**、`spots` は `lat` / `lon`、
  `azabudai/*.json` は **`lng`**（`lon` で引くと黙って `None` が返る）。
  このリポジトリの `/v1/samples` の `points` は `lon,lat`、GeoJSON も経度が先です。
- **地下と屋内を歩行グラフに繋いでください。** 麻布台ヒルズは地下通路が実質いちばんの
  日陰ルートです。`corridors*.json` の `covered: true` / `underground_m > 0` のエッジは
  solar penalty = 0 として扱うのが素直だと思います。
- `corridors.json` の `covered` は bool、`corridors_auto.json` は `"partial"` という
  **文字列も入ります**（型が違う）。
- `survey_crossings.json` の調査値は `read` の中にネストしています
  （トップレベルで引くと373件すべて `None`。実際に踏みました）。
- `places.json` のトップレベルの `count: 77` は**実件数 165 と合っていません**（古い残骸）。
  `osm_landmarks.json` の `count` は正しい値です。
- `courses.json` の `shade_ratio` は **OSM の建物高さ**で計算した値、
  いま Lambda が返す `shade_ratio_now` は **PLATEAU LOD2** で計算した値で、**別物**です。
- 環境プロファイルは直線 1.5km が上限なので、ループをそのまま1回では引けません。
  **スポット間を1脚ずつ `profile=shade` で直列に引いて組み直す**形になります（合計15脚）。

## 言葉づかい

「日陰」と言い切らず **「直達日射が少ない」**が原意です（雲の減衰も含むため）。
`selection_state` が `compared` 以外のとき、`coverage_fraction` が 80% 未満のときは
**率を出さない**でください（0% と表示しない）。

## 出典とライセンス

- **LINKS:POWER of DATA x DATA 2026ハッカソンイベント**（運営の必須クレジット）
- © OpenStreetMap contributors（ODbL）
- 国土交通省 Project PLATEAU 東京23区 LOD2（加工済み）
- 写真は Wikimedia Commons（作者・ライセンスは `photos/photos.json` に全件）

**Google ドライブで限定公開されているデータは1件も含んでいません**
（イベント終了後に削除する義務があるものなので、ここには入れていません）。
