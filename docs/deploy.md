# GitHub Actions → AWS OIDC → SSM → EC2

PRで `uv.lock` を使ってテストし、`main` 更新後にテスト済みのコミットを配備します。組織のActionsポリシーに合わせ、ワークフローはシェルステップだけで構成しています。OIDCのSTS認証情報は15分間有効です。

GitHubのロールはこのリポジトリの `main` の不変Subjectを信頼し、専用S3バケットへの配備物の書き込みと、指定EC2・専用SSM Documentへの `SendCommand` を許可します。結果ポーリングのため、東京リージョンの `ssm:GetCommandInvocation` も許可します。EC2はインスタンスロールでS3から配備物を読み、SHA-256を検証します。SSMへの接続にはVPC内の `ssm` と `ssmmessages` のInterface Endpoint、配備物の読み込みには既存のS3 Gateway Endpointを使います。

依存パッケージはGitHub上でAL2023 x86_64・CPython 3.11互換のwheelにして渡します。EC2では `uv` がハッシュで検証し、オフラインの仮想環境にインストールします。配備管理コードはOSのPythonで実行し、リリースはroot管理の `/opt/tokyo-ec2-backend` に置きます。新しい版のテストは非特権ユーザーと `no-new-privs` で実行してからsystemdを切り替え、サービスまたはAPIのヘルスチェックが失敗すると直前の版に戻します。計算機は使用するモジュールと依存パッケージが変わるリリースを、計算中の枠を中断しない境界で有効化します。配信機は 48 枠、最古・最新の格子読み取り、地図と徒歩ルートの実データを確認します。過去の格子データ、観測入力、PLATEAU、ALB設定は配備物の外にあります。

配信機は API とフレーム同期の起点、そこから参照する Python モジュール、依存パッケージのロックが同じで、`/health` と `/ready` に成功した場合に、既存プロセスを維持します。SSM には `Serving runtime unchanged` が記録されます。データの準備ができていないときは配備を失敗として報告します。実行コードが変わるリリースは通常どおり配信機のデータを検証して切り替えます。単一の配信機を再起動する間は、EC2 が担当する API で一時的にリクエストが失敗する場合があります。

## 初回だけ必要な設定

1. `infra/deploy/aws.yaml` を `CAPABILITY_IAM` 付きで東京リージョンに配備します。既存のGitHub OIDCプロバイダーがあればARNを渡します。対象EC2のVPC・プライベートサブネット・SG・既存インスタンスロールを指定します。2つのInterface EndpointにはAWS利用料がかかります。
2. 既存S3 Gateway Endpointのポリシーが制限付きの場合は、`bash infra/deploy/allow-s3-endpoint.sh <Endpoint ID> <ArtifactBucket> <EC2 Role ARN>` で既存の許可を保ったまま配備物の読み取りを追加します。
3. GitHub Repository Variablesに、スタック出力から `DEPLOY_BUCKET`、`DEPLOY_ROLE_ARN`、`DEPLOY_SSM_DOCUMENT` を登録し、`DEPLOY_INSTANCE_ID` に計算EC2 IDを登録します。計算と配信を分離した環境では、スタックの `ServeInstanceId` とリポジトリ変数 `DEPLOY_SERVE_INSTANCE_ID` に配信EC2 IDを設定します。
4. EC2に `infra/deploy/deploy.py`、`run-service.sh`、`install-host.sh` と、Linux x86_64版の `uv` バイナリを管理者として配置し、`sudo bash install-host.sh <ArtifactBucket> <uvのパス>` を実行します。既存の `/srv/tokyo-compute/runtime/bin/python3.11` を利用します。
5. Systems Managerで対象EC2が `Online` であることを確認し、PRを通常の手順で `main` にマージします。配備結果はActionsとSSM Run Commandで確認できます。GitHub Secretsへの長期認証情報の登録は不要です。

計算と配信を分離した環境では、単一の SSM Command で同じリリースを両機に配備し、両機の成功を待ちます。照明計算機には、`BakeInstanceId` と `DEPLOY_BAKE_INSTANCE_ID` を指定すると同じリリースのポインターを S3 に発行します。起動時に `apply-bake-current.py` が署名済みブランチからのリリースを SHA-256 で照合し、uv のオフライン環境に展開します。新コードは進行中の計算を止めず、次にスケジュールされた計算から使用されます。ホストの役割に応じて systemd の再起動対象を選びます。初回構築と切り替え手順は [計算・配信インスタンスの分離](../infra/split/README.md) を参照してください。

- [GitHubのOIDC Subject](https://docs.github.com/en/actions/reference/security/oidc)
- [SSMのVPCエンドポイント](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html)

ソース収集機は専用 SSM Document を使用します。配備スタックの `CollectorInstanceId` と
`CollectorSsmDocumentName` に対象を登録し、出力 `CollectorPublisherRoleArn` を
`DEPLOY_COLLECTOR_ROLE_ARN` に設定します。収集機用ロールは当該機と Document と
専用の `releases/collector/` に限定してアクセスします。
