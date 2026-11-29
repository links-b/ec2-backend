# 計算・配信インスタンスの分離

[![計算 EC2、非公開 S3、配信 EC2 のデータ転送と、iOS から ALB を通る双方向の API 通信](../../docs/diagrams/aws-compute-serving-split.png)](../../docs/diagrams/aws-compute-serving-split.png)

計算 EC2 の `tokyo-frame-publisher` が、完成済みの 1 m 格子をシャードごとの
tar として非公開 S3 の `frames/<UTC スロット>/` に送る。各 tar は既存の
256 × 256 Zstandard ブロックを内包する。36 シャードのアップロード後に
サイズと SHA-256 を記載した `index.json` を発行する。

配信 EC2 の `tokyo-frame-mirror` は read-only IAM ロールで完成済みスロットを
取得し、サイズ、ハッシュ、ファイル名を検証する。作業ディレクトリの rename で
一括公開するため、API に途中のスロットは見えない。配信 EC2 は直近 24 時間と
更新・復旧のための短い余裕分を保持する。S3 は 3 日で現行オブジェクトを期限切れにし、
非現行版と中断したマルチパートアップロードもライフサイクルで削除する。

両 EC2 のデータ転送は VPC 内の S3 Gateway Endpoint 経由の HTTPS を使い、
EC2 間の接続用ポートは開けない。S3 は TLS と指定 VPC Endpoint を必須にし、
計算ロールだけに `frames/` への書き込みを許可する。配信 EC2 は公開 IP を持たず、
インバウンド TCP 8765 は既存 ALB の Security Group に限定する。ALB の mTLS・
WAF は既存の構成を使う。

配信 EC2 の初回同期では、10 枠を保持した時点で 150 GiB の gp3 のうち
約 8.2 GiB を使用した。計測値には OS と作業データを含む。スロットの
圧縮率は時刻と気象条件で変わるため、運用時は `df -h /srv/tokyo-serve` と
`journalctl -u tokyo-frame-mirror` で使用量と同期状況を確認する。

## 初回のセットアップ

1. `api-archive.yaml` を既存 VPC のプライベートサブネットにデプロイする。
   パラメーターには既存 ALB、SSM エンドポイント、S3 Gateway Endpoint、
   計算ロール、配布用 S3 バケットを指定する。
2. `allow-shared-s3.sh` に S3 Gateway Endpoint ID、格子アーカイブのバケット名、
   計算ロール ARN、配信ロール ARN、GitHub リリースのバケット名、
   初回セットアップのバケット名をその順に渡す。照明計算用 EC2 がある環境では、最後に
   その IAM ロール ARN を渡して入力の読み取りと照明成果物の書き込みを許可する。
   既存ポリシーに必要な許可を追加する。
3. `build-api-bootstrap.sh` に既存の CPython ランタイムの `.tar.zst` と出力先
   `.tar.gz` を渡す。作成物を `incoming/bootstrap/serve/` にアップロードする。
   AWS 管理者が SSM 経由で取得し、SHA-256 を照合して展開してから
   `install-api-host.sh <格子アーカイブのバケット名> <GitHub リリースのバケット名> <取り込み用バケットのバケット名>`
   を実行する。配信機では uv をオフラインで使用する。
4. 計算 EC2 に `tokyo-frame-publisher.service` をインストールし、
   `/etc/tokyo-frame-archive` の `TOKYO_ARCHIVE_BUCKET` に格子アーカイブの
   バケット名を設定してサービスを有効化する。実行中のリリースには
   `ec2_frame_sync.py` が必要。
5. `../deploy/aws.yaml` の `ServeInstanceId` と GitHub リポジトリ変数
   `DEPLOY_SERVE_INSTANCE_ID` に配信 EC2 の ID を設定する。
   両機に現行の `deploy.py` と `run-service.sh` をインストールする。
   GitHub Actions は main へのマージ後、固定 SSM Document を通じて両機を更新し、
   それぞれの実行結果を検証する。AWS での操作に GitHub Secrets は不要。

## 地図・歩行者・日射データの更新

非公開の取り込みバケットの `incoming/static/<map|routing>/<manifest-sha256>/` に
元ファイルを置く。照明の成果物は `incoming/static/lighting/releases/<manifest-sha256>/` に置く。UTF-8 の `manifest.json` にファイルごとの `path`、`bytes`、
`sha256` を `files` 配列として記録し、マニフェストを最後に送る。
配信 EC2 の SSM 管理コマンドから
`/usr/local/libexec/tokyo-ec2-deploy/install-static-data.py <取り込み用バケット> <map|routing|lighting> <manifest-sha256>`
を実行する。インストーラーは許可されたファイル名と全ハッシュを検証し、
`/srv/tokyo-serve/map-data`、`/srv/tokyo-serve/pedestrian-data`、
または `/srv/tokyo-serve/lighting-data` を
アトミックに切り替える。直前のデータ版を保持し、さらに古い版は削除する。
`lighting` は `geometry.sqlite3` と最大 50 個の `slots/<UTC>.sqlite3` を許可する。
UTC 名は 30 分単位を使う。地物だけの世代もインストールできる。
照明の計算 EC2 は成果物とマニフェストの送信後に
`incoming/static/lighting/current.json` を更新する。内容は
`{"manifest_sha256":"<64文字の小文字 SHA-256>"}`。配信側の
`tokyo-lighting-mirror.timer` が 1 分ごとに更新を確認し、
マニフェストと成果物を検証してから公開ポインターを切り替える。自動更新は、公開済みの
世代より最新時刻が古い成果物を拒否する。

### Lambda 向け地図カタログの更新

配信 EC2 の `/etc/tokyo-map-catalog-bucket` に専用 S3 バケット名を設定すると、地図インストーラーは
地図世代を切り替える前に、マニフェストと Lambda の応答サイズ上限を検証する。切り替え後は
検証済みの PLATEAU と OSM カタログを
`catalogs/v1/current.json` に一度の PUT で格納する。配信 EC2 のロールにこのキーへの書き込みを許可し、
カタログ Lambda のロールに同じキーの読み取りを許可する。配信 EC2 は S3 VPC エンドポイントを使う。
アップロードが失敗した場合、直前の地図世代を EC2 に保持し、S3 の公開済みカタログを配信し続ける。
配信 EC2 の `tokyo-map-catalog-sync.timer` が 1 分ごとに公開を再試行する。
成功した世代はローカルに記録し、次の地図世代が有効になるまで PUT を省略する。
配信 EC2 を新規構築する場合は `install-api-host.sh` の第 4 引数に専用バケット名を渡せる。

専用バケットへの最初の公開は、現行の配信 EC2 を対象とした SSM コマンドで実行する。

```bash
/usr/local/libexec/tokyo-ec2-deploy/publish_map_catalog.py "$CATALOG_BUCKET"
```

## 切り替えと切り戻し

1. 配信 EC2 上で `/health` と `/ready` が HTTP 200 を返すことと、
   ターゲットが `healthy` であることを確認する。データ準備中の新規環境では
   `ServeHealthCheckPath=/health` で起動し、データを検証してから `/ready` に切り替える。
2. 既存 ALB の `../regional-api/alb.yaml` へ `DedicatedTargetGroupArn` を渡して
   mTLS の配信先を新ターゲットグループに切り替え、mTLS クライアントから検証する。
   同じリクエストがクライアント証明書なしでは TLS 接続時に拒否されることも確認する。
3. 確認後に、計算 EC2 の `/etc/tokyo-ec2-deploy-role` を `compute` に設定し、
   計算機の API を停止・無効化する。ALB の `AllowLegacyBackendIngress=false` で
   計算機への API ポートを閉じ、分離スタックの `EnablePrewarmListenerRule=false` で
   切り替え前のヘルスチェック用ルールを撤去する。
4. 計算機への切り戻しは、災害時にラスターだけを配信する縮退運転。地図、徒歩経路、
   GI テクスチャは配信 EC2 に置かれている。縮退運転に移る場合は計算機の役割を
   `combined` にして API を起動し、既存 ALB の `AllowLegacyBackendIngress=true`
   を適用する。計算 EC2 のローカルで `/health` の HTTP 200 と 48 枠を確認し、
   `DedicatedTargetGroupArn` を空に戻す。公開 mTLS API でラスターの取得も確認する。

## 監視と端末証明書の運用

CloudWatch の `AWS/ApplicationELB` で、配信ターゲットの `UnHealthyHostCount` と、
ALB・配信ターゲットそれぞれの HTTP 5xx を監視する。アラームは CloudWatch 上で確認できる。
配信ターゲットグループは内部の `/ready` を 10 秒間隔で確認する。
`/ready` は、最新の正常枠が現在より 2 枠以内にある連続 48 枠、PLATEAU・OSM、
徒歩経路インデックス、最新公開 GI 枠のテクスチャと形状を小さく読み取り、
結果を 30 秒間再利用する。`/health` はプロセスとラスター保存先の稼働確認に使う。
公開リスナーは両パスを転送しない。ターゲットが 1 台の場合、ALB は全ターゲットが
異常でも転送を継続する。CloudWatch と認証済み API で障害を検知し、必要に応じて
ラスター限定の縮退運転に切り替える。
[ALB のヘルスチェックとフェイルオープン](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/target-group-health-checks.html)
[ALB のメトリクス](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html)

端末ごとに独立したクライアント証明書を発行し、シリアル番号を記録する。失効が必要な場合は、
対象シリアル番号を含む発行 CA 署名済みの CRL を非公開 S3 に保存し、
`add-trust-store-revocations` で既存の ALB Trust Store に登録する。対象端末の拒否と
継続利用中の端末の成功を確認してから、置き換え済み CRL を
`remove-trust-store-revocations` で外す。CA 自体を移行する場合は、新旧 CA の信頼を
重ねてから端末を切り替える。
[ALB mTLS の失効管理](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/configuring-mtls-with-elb.html)

専用配信 EC2 では、systemd の `TOKYO_API_WORKERS`、`TOKYO_API_ADMISSION_MS`、
`TOKYO_API_ACCEPT_BACKLOG` で受け入れ枠を調整する。初期値は同時処理 8 件、
空き待ちの上限 80 ms、TCP backlog 64 件。
通常リクエストの全体予算は `TOKYO_API_GLOBAL_CREDITS_PER_SECOND` を毎秒 90 クレジット、
`TOKYO_API_GLOBAL_BURST` を 1,800 に設定する。証明書ごとの 120 クレジットの
上限と毎分 120 クレジットの補充も併用する。未設定の単体実行には毎秒 20、
バースト 1,200 の既定値を適用する。
地図・照明アセットの全体予算は `TOKYO_API_ASSET_GLOBAL_CREDITS_PER_SECOND` を毎秒
128 クレジット、`TOKYO_API_ASSET_GLOBAL_BURST` を 512 に設定する。証明書ごとに
毎秒 32 クレジットを上限 128 まで補充する。同時にアセットを処理できる件数は
HTTP ワーカーの半数（最小 1 件）で、本番の 8 ワーカーでは 4 件となる。
