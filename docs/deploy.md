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

## Encoder and telemetry rollout

| Component | Production release path | Activation and verification |
| --- | --- | --- |
| Raster compute and regional API | [EC2 workflow](../.github/workflows/ec2.yml) after protected-main merge | Verify both SSM targets, the authenticated API and the 48-slot raster window. |
| Source collector | [Collector workflow](../.github/workflows/collector.yml) and its dedicated SSM document | Verify the upstream observation and archive publication timestamps. |
| ALB catalog and asset Lambda | [Catalog workflow](../.github/workflows/catalog-lambda.yml) | Probe the candidate before promoting the live alias. |
| Walking loop jobs | The EC2 workflow ships the worker. Apply the regional ALB stack with the exact `POST`/`DELETE` loop job listener rule. | Use the same source IPv4 address to submit, poll and cancel. Verify job ID isolation from a different source IPv4 address and confirm synchronous one-way routes still respond. |
| Map and lighting asset limits | The EC2 workflow ships the application budgets. The operator updates the regional ALB stack to split the WAF budgets. | Verify the independent rate rules and authenticated asset and route responses. [Asset budget rollout](#asset-budget-rollout) |
| Lighting EC2 and texture encoder | The EC2 workflow publishes the bake application pointer. The operator applies the encoder CloudFormation stack using a checksummed ZIP. | Update the coordinator and encoder together when the codec revision changes. Run a private single-tile canary before switching the bake worker configuration. |
| Aurora DSQL telemetry | The EC2 workflow ships the API writer. The operator applies the telemetry stack, schema, and systemd configuration. | Verify a synthetic observation through the private API and remove its rows. Enable or disable the exact POST listener rule through the stack. |

The bake application pointer `deployment/bake-current.json` and the published
lighting data pointer `incoming/static/lighting/current.json` have separate
lifecycles. The daily worker adopts the former at startup. It updates the latter
only after the complete slot passes validation and its manifest and assets are
uploaded. The serving host verifies the data mirror before replacing its active
release. A rerun can therefore be active while the API continues serving the
last complete bake.

The dedicated [lighting worker](../infra/lighting/README.md) and
[encoder](../infra/lighting-encoder/README.md) runbooks cover canaries, queue
limits, compatible artifact versions and rollback. The
[telemetry runbook](../infra/telemetry/README.md) covers the PrivateLink address,
SQL grants, application smoke test, ingress activation and retention during a
rollback. Changes to those stacks are outside the protected-main application
workflows.

## Asset budget rollout

1. Deploy the EC2 application through the protected-main workflow. An existing
   host uses the new application defaults for the asset budget. The systemd unit
   records the same values for new hosts. Check the SSM result and verify that an
   authenticated `GET /v1/lighting/slots` succeeds.
2. Save the deployed regional edge template and parameters, then review a
   CloudFormation change set for `infra/regional-api/alb.yaml`. Keep the existing
   parameter values, including the target group, trust store bundle version,
   and approved shared egress CIDRs. The new asset limits default to 480 and
   4,800 requests per source IP in 60 seconds. Apply the change set after
   confirming the existing ALB, listener, and trust store are retained.
3. Confirm that the asset-only WAF rules and the rules for all other requests
   are active. With one enrolled test client, fetch visible 2D and 3D textures
   and meshes, and verify walking routes, loop job polling, and place search
   during asset downloads. Compare asset WAF blocks, EC2 asset `429` and `503`
   responses, and the rate and latency of walking and search responses.

For a rollback, restore the previous edge template with its original parameters
and use the previous verified EC2 release if the application change also needs
to be reverted. WAF rate counters reset when a rule's settings change.

## HTTPS-only edge rollout

For an existing mTLS deployment, first enable ALB X-Forwarded-For append mode
with client ports disabled. Deploy the EC2 and Lambda handlers, then apply the
regional ALB template with `RequireClientCertificate=false`. The WAF
rate-limits the original network source and the private EC2 uses the final
address appended by the ALB. Validate a request with the server CA and no
client identity from each serving path. The trust store is retained for edge
rollback with `RequireClientCertificate=true`.
[AWS ALB forwarded headers](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/x-forwarded-headers.html)

## Native walking solver

The offline EC2 release includes a hash-pinned Rust wheel built with Rust
1.75.0. The wheel uses the host's glibc 2.34 ABI and the existing routine
verify-and-install path. The serving host installs it with the Python
dependencies, without downloading a toolchain. The release smoke test requires
both native search entry points and runs the walking graph and exploration
contract tests through them.

A source checkout without the wheel uses the Python solver for local
development. To run the same native contract tests from a source checkout,
set `TOKYO_WALKING_NATIVE_LIBRARY` to the absolute path of the built
`search.so`.

## Azabudai street-object meshes

The Azabudai layer uses the existing PLATEAU catalog and mesh release. The
full mesh is served by EC2 and the overview by the existing Lambda asset pack.
Both draw the same procedural street objects alongside the PLATEAU building
scene in USDZ. The source is the pinned Hikagemichi handoff and the Kantō OSM extract.

1. Fetch the source branch with
   `git fetch origin data/hikagemichi-azabudai`. Generate the placements with
   `uv run --locked --with osmium python scripts/ec2_hikagemichi_placements.py /tmp/placements.json --osm-pbf /path/to/kanto.osm.pbf`.
2. The repository includes the original model templates. To regenerate them
   using Blender, run
   `blender --background --factory-startup --python scripts/ec2_blender_hikagemichi.py -- --output assets/hikagemichi/mesh_templates.json`.
3. Build a new immutable map release from an unmodified base using
   `uv run python scripts/ec2_add_hikagemichi_mesh.py /path/to/base-map /path/to/new-map /tmp/placements.json`.
   The command reports the manifest SHA-256. Stage under
   `incoming/static/map/<manifest-sha256>/` and upload the manifest after its
   referenced objects. Activate via the existing `install-static-data.py`
   procedure with the configured ingest bucket and manifest digest.
4. Query `/v1/plateau/tiles?bbox=139.7405,35.6615,139.743,35.664` over HTTPS.
   Download a tile with `street_objects` at both LODs, and check that the
   response ETags match the catalog. Confirm that both GLB scene graphs
   contain the original building geometry and the supplemental group.

### Convert a map generation to USDZ

After adding the street-object layer, convert the complete staged GLB generation
with `uv run --locked --with usd-core==25.11 python scripts/ec2_convert_plateau_usdz.py /path/to/glb-map /path/to/usdz-map`.
The output preserves footprint and OSM data and uses a new manifest digest.
Roll out the EC2 and catalog Lambda code before activating the new map manifest.
Validate `model/vnd.usdz+zip`, the decoded archive, and the catalog ETag for
each LOD after activation.

### Prewarm baked-lighting USDZ meshes

The serving backend converts the stable geometry atlas to USDZ while the bake
and texture publication pipeline continues using its original atlas layout.
To prewarm the current atlas, run
`uv run --locked python scripts/ec2_lighting_usdz.py /path/to/geometry.sqlite3 /path/to/lighting-usdz.sqlite3`.
Verify the artifact digest, then install the file atomically beside the
serving instance's `lighting-data` symlink. Cache rows are keyed by the SHA-256
of the input mesh, so a later release with a different atlas is converted on
demand. The serving backend bounds concurrent cold conversions. Replace the
prewarm cache when the active atlas changes to retain low-latency requests.
The slot databases and their PNG and KTX2 payloads need no migration.

### Add exact CityGML detail levels

Build from an active-format USDZ map with
`uv run --locked --with mapbox-earcut==2.1.0 python scripts/ec2_add_plateau_lods.py /path/to/base-usdz-map /path/to/detailed-map /path/to/tokyo-2022.zip --takeshiba /path/to/takeshiba-sample.zip`.
Use the official [Takeshiba sample](https://www.geospatial.jp/ckan/dataset/plateau-tokyo-takeshiba-2023).
Only the relevant building GML members are needed if staging a subset ZIP.
An optional `--inventory` JSON object maps source ZIP member paths to
levels and avoids parsing members known to have no detailed geometry.
The resulting immutable map includes the old overview asset pack and keeps
its existing ETags. Ship the EC2 API before activating the new manifest.
