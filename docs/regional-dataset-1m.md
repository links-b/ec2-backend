---
license: other
language:
  - ja
tags:
  - geospatial
  - weather
  - solar-irradiance
  - ultraviolet
viewer: false
---

# 首都圏の1 m紫外線・直達日射・鉛直風速

公開対象は **{{START}}〜{{END}} JST** の5分間隔、288時刻です。各時刻に、首都圏1都7県の本土側を含む300 km四方の地表を300,000行×300,000列で収録します。各値は1 m四方のセル中心で実際にモデルを評価した結果です。配布ファイルを展開すると値を読み取れます。

## 公開状況

`manifest.json` の `slots_utc` は対象時刻の一覧です。各時刻のフォルダに `index.json` があると、その時刻の36シャードが揃っています。索引の作成前に配布を開始したシャードも読み取れます。

## ファイル構造

`data/YYYYMMDDTHHMMSSZ/yRRRRRR-xCCCCCC.tar` の時刻はUTCです。ファイル名の数値は北西端からの行・列オフセットで、1シャードは50,000 m四方です。tarの各メンバーは `RRRRRR-CCCCCC.{uv,wind,solar}.bin.zst` で、数値はメンバー自身の北西端からの通算行・列です。

各メンバーに含まれるすべてのZstandardフレームを順番に展開すると、**10,000行×10,000列のC順の数値配列**が得られます。東向きが列の増加、南向きが行の増加です。

| メンバー | 型 | 意味 |
| --- | --- | --- |
| `.uv.bin.zst` | uint8 | 同時刻の晴天で開けた地表を100%とした紫外線到達率。255は建物に覆われた地点。 |
| `.solar.bin.zst` | little-endian int16 | 地表水平面の直達日射、W/m²。直射影と夜間は0、建物に覆われた地点は−32768。 |
| `.wind.bin.zst` | little-endian int16 | 地上10 mの鉛直風速、mm/s。正は上昇、負は下降。−32768は欠損用の予約値。 |

日射は太陽からの直射成分です。雲の透過率、太陽高度と大気の減衰、建物の遮蔽を用います。紫外線は直射と天空散乱、外壁の一回反射を含む相対推定です。鉛直風速は広域気象場からの診断値で、1 mは計算結果を評価する間隔です。雲の観測と気象モデルの空間解像度、および東京23区の公開PLATEAU LOD1の範囲がモデルの細かさを決めます。

### 座標

地図座標の原点は北緯35.68124°、東経139.76713°です。緯度・経度をラジアンで表すと `R = 6378137 × cos(φ₀)`、`x = R × (λ − λ₀)`、`z = R × (asinh(tan φ₀) − asinh(tan φ))` です。全域の北西端は `(x,z)=(-180000,-170000)` m、南東端は `(120000,130000)` mです。行 `r`、列 `c` のセル中心は `x=-180000+c+0.5` m、`z=-170000+r+0.5` mです。

### 読み込み例

```python
import tarfile
import numpy as np
import zstandard as zstd

with tarfile.open("y000000-x000000.tar") as shard:
    with shard.extractfile("000000-000000.solar.bin.zst") as compressed:
        with zstd.ZstdDecompressor().stream_reader(compressed, read_across_frames=True) as reader:
            raw = reader.read()
    solar = np.frombuffer(raw, dtype="<i2").reshape(10000, 10000)
    print(solar[0, 0])
```

## 出典

- 建物モデルは東京都のPLATEAU 2022年度 CityGML v2からLOD1を抽出し、三角形分割と外壁分類を実施しました。 [東京23区の元データ](https://www.geospatial.jp/ckan/dataset/plateau-tokyo23ku-2022) · [PLATEAU利用条件](https://www.mlit.go.jp/plateau/site-policy/)
- 気象入力は気象庁JMA MSMの時別値をOpen-Meteoから取得・補間したものです。APIデータはCC BY 4.0です。 [Open-Meteo](https://open-meteo.com/en/license)
- 雲の厚さと透過は気象庁ひまわり9号観測を再投影・加工した推定値です。 [JMA / NOAA Open Data](https://registry.opendata.aws/noaa-himawari/)
