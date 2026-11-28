# Zstandard 1 m格子のmTLS配信

`iOS / CLI → HTTPS 443 → ALB (mTLS verify) + WAF → プライベートEC2:8765`

Shield StandardはAWS側で自動適用されます。ALBはサーバー証明書を提示し、S3に置いた公開クライアントCAバンドルで端末のクライアント証明書を検証します。WAFのリージョナルWeb ACLは同一送信元IPの60秒間100リクエストを初期値とし、超過を検知すると429を返します。EC2の8765/TCPはALBのセキュリティグループからだけ許可します。ターゲットへの通信はVPC内のHTTPです。

- [ALBのmTLS verify](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html)
- [AWS WAFのレートベースルール](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-statement-type-rate-based-high-level-settings.html)
- [Shield Standard](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-standard-summary.html)

## API

- `GET /v1/snapshots` は保存が完了したUTC時刻、格子の原点、形状、レイヤー仕様を返します。
- `GET /v1/region?slot=YYYYMMDDTHHMMSSZ&layer=wind&row=169500&col=179500&height=256&width=256` は指定したセル範囲のレイヤーを1つのZstandardフレームで返します。
- `row` と `col` は左上から南・東に数えた0始まりの整数です。配信APIは既存格子の行列座標を使います。緯度経度から格子への変換については [データセットの座標仕様](regional-dataset-1m.md) を参照してください。
- 応答の `Content-Type` は `application/zstd` です。展開後はヘッダーのない行優先配列です。`X-Raster-Height`、`X-Raster-Width`、`X-Raster-Dtype`、`X-Raster-Nodata` が配列を記述します。風と日射はリトルエンディアンの符号付き16ビット、紫外線は符号なし8ビットです。
- 1回の読み出しは最大24ソースブロック、軸ごとに1,024セル、展開後2 MiBです。ALBから受け取ったクライアント証明書の識別子ごとに毎分120ブロック、全体で毎分1,200ブロックを定常上限とします。最大同時処理は4件、OSのlisten backlog設定値は8です。制限を超えた場合は413、429または503を返します。
- `/health` はターゲットグループの内部ヘルスチェックです。ALBの公開リスナーでは `GET /v1/snapshots` と `GET /v1/region` を転送します。

## AWSで用意するもの

1. 同一VPCの異なるAZにある、インターネットゲートウェイへのルートを持つ2つ以上のALB用サブネットと、配信APIを実行するプライベートEC2。ALB用サブネットのうち1つをEC2と同じAZに置きます。
2. 配信ホスト名と、同じリージョンのACMにある発行済みサーバー証明書。一般配信では所有するDNS名の証明書を使い、そのDNSをALBへ向けます。検証の `regional-api.test` では手元のクライアントが検証用サーバーCAを明示的に信頼します。
3. クライアントCAの**公開**PEMバンドルを非公開S3に登録します。CAの秘密鍵は発行側で管理し、端末やCLIごとにクライアント証明書を個別に発行します。失効はALBのTrust StoreにCRLを登録して反映します。[ALBのTrust Storeと失効](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/configuring-mtls-with-elb.html)
4. CloudFormationを操作するロールに、ELBv2、WAFv2、対象SGの作成・変更、Trust StoreのCAバンドル読み取りに必要な権限を付けます。初回にELB用サービスリンクロールが必要なアカウントでは、その作成権限も必要です。

## デプロイ

EC2の保存サービスが稼働しているホストで、`ec2_region_api.py`、`ec2_blocks.py`、`ec2_format.py`、`regional_store.py` を `/srv/tokyo-compute/scripts/` に配置します。既存のPython環境にNumPyとZstandardが必要です。ユニットを配置し、ローカルのヘルスチェックを確認します。

```sh
sudo install -m 0644 tokyo-regional-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tokyo-regional-api
curl --fail http://127.0.0.1:8765/health
```

EC2の既存SGは8765/TCPの広い許可がないものを指定します。CloudFormationはALBのSGからの8765/TCPだけを追加します。以下の変数には実環境の値を指定します。スタック名はTrust Store名に使うため32文字以内です。

```sh
aws cloudformation deploy --stack-name "$stack" \
  --template-file infra/regional-api/alb.yaml \
  --parameter-overrides VpcId="$vpc" PublicSubnets="$public_subnets_csv" \
    BackendInstance="$instance" BackendSecurityGroup="$backend_sg" \
    ServerCertificateArn="$server_acm_arn" ClientCaBucket="$ca_bucket" \
    ClientCaKey="$ca_key" AllowedClientCidr="$client_ipv4_cidr"
```

EC2のAZに既存の公開サブネットがなければ、`TargetAzPublicSubnetCidr`、`TargetAvailabilityZone`、`PublicRouteTableId` を追加指定できます。スタックは未使用CIDRにALB用サブネットを作り、指定した既存の公開ルートテーブルに関連付けます。この場合は `PublicSubnets` に別AZの既存公開サブネットを1つ以上指定します。

検証用スタックでは作業ホストの送信元IPv4 /32を許可します。証明書と鍵はGitの外で管理します。CLIではALBのDNS名へ接続しつつ、証明書のホスト名とチェーンを検証できます。

```sh
curl --fail --cacert "$server_ca" --cert "$client_cert" --key "$client_key" \
  --connect-to "regional-api.test:443:${alb_dns}:443" \
  https://regional-api.test/v1/snapshots
```

iOSでは `URLSession` のクライアント証明書チャレンジに端末固有の `SecIdentity` を渡し、サーバー証明書は通常のホスト名・信頼チェーン検証を通します。[URLSessionの認証チャレンジ](https://developer.apple.com/documentation/foundation/urlsessiondelegate/urlsession(_:didreceive:completionhandler:))
