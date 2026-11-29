# Zstandard 1 m格子のmTLS配信

`iOS / CLI ↔ HTTPS 443 ↔ ALB (mTLS verify) + WAF ↔ プライベートEC2:8765 または Lambda`

Shield StandardはAWS側で自動適用されます。ALBはサーバー証明書を提示し、S3に置いた公開クライアントCAバンドルで端末のクライアント証明書を検証します。WAF のリージョナル Web ACL は送信元 IP ごとに、経路・検索を含む通常リクエストと地図・照明アセットを独立して 60 秒間集計します。各しきい値の超過を検知すると 429 を返します。EC2の8765/TCPはALBのセキュリティグループからだけ許可します。ターゲットへの通信はVPC内のHTTPです。

- [ALBのmTLS verify](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html)
- [AWS WAFのレートベースルール](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-statement-type-rate-based-high-level-settings.html)
- [Shield Standard](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-standard-summary.html)

## API

- `GET /v1/snapshots` は保存が完了したUTC時刻、格子の原点、形状、レイヤー仕様を返します。
- `GET /v1/region?slot=YYYYMMDDTHHMMSSZ&layer=wind&row=169500&col=179500&height=256&width=256` は指定したセル範囲のレイヤーを1つのZstandardフレームで返します。
- `row` と `col` は左上から南・東に数えた0始まりの整数です。配信APIは既存格子の行列座標を使います。緯度経度から格子への変換については [データセットの座標仕様](regional-dataset-1m.md) を参照してください。
- 応答の `Content-Type` は `application/zstd` です。展開後はヘッダーのない行優先配列です。`X-Raster-Height`、`X-Raster-Width`、`X-Raster-Dtype`、`X-Raster-Nodata` が配列を記述します。風と日射はリトルエンディアンの符号付き16ビット、紫外線は符号なし8ビットです。
- 格子の1回の読み出しは最大24ソースブロック、軸ごとに1,024セル、展開後2 MiBです。EC2で処理する通常リクエストには、証明書あたり毎秒2クレジットを最大120まで、本番の全体枠では毎秒90クレジットを最大1,800まで補充します。アセットは証明書あたり毎秒32クレジットを最大128まで、全体枠では毎秒128クレジットを最大512まで補充します。本番の HTTP ワーカー8件のうち、アセットを同時処理できるのは最大4件です。ワーカーの待機上限は80 ms、listen backlog設定値は64です。Lambda にルーティングされるパスは [API 仕様](api.md#request-and-response-behavior) を参照してください。
- `/health` は内部の稼働確認、`/ready` は配信ターゲットグループのデータ準備確認です。ALB の公開リスナーは `/v1/*` を転送します。

## 共有送信元のレート制限

`ApprovedSharedEgressCidrs` に登録するのは、既存のネットワーク許可を受けた固定 IPv4
送信元の `/32` のみです。空に戻すと共有送信元ルールを取り外し、全送信元に
標準のしきい値を適用します。セキュリティグループと mTLS の許可は別に判定し、
EC2 は証明書ごとの予算と実際の処理コストを使った全体予算も適用します。

| 対象 | 標準のしきい値 | 承認済み共有送信元のしきい値 |
| --- | --- | --- |
| 経路・検索を含む通常リクエスト | `WafIpRequestsPerMinute` (100) | `WafSharedEgressRequestsPerMinute` (1,200) |
| 地図・照明アセット | `WafAssetIpRequestsPerMinute` (480) | `WafAssetSharedEgressRequestsPerMinute` (4,800) |

WAF のレート判定は近似であり、共有 IP の値は同時処理数や一定の処理速度を保証する値では
ありません。レート設定を変更すると、既存カウンターがリセットされます。
[AWS WAF のレート判定](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-statement-type-rate-based-caveats.html)

## AWSで用意するもの

1. 同一VPCの異なるAZにある、インターネットゲートウェイへのルートを持つ2つ以上のALB用サブネットと、配信APIを実行するプライベートEC2。ALB用サブネットのうち1つをEC2と同じAZに置きます。
2. 配信ホスト名と、同じリージョンのACMにある発行済みサーバー証明書。公開DNSで解決できるALBホスト名を使います。サーバー証明書のSANにはALBホスト名を設定し、クライアントにはサーバーCAを配布します。配信EC2の切り替えでは現在のALBと証明書を保持します。
3. クライアントCAの**公開**PEMバンドルを非公開S3に登録します。CAの秘密鍵は発行側で管理し、端末やCLIごとにクライアント証明書を個別に発行します。失効はALBのTrust StoreにCRLを登録して反映します。[ALBのTrust Storeと失効](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/configuring-mtls-with-elb.html)
4. CloudFormationを操作するロールに、ELBv2、WAFv2、対象SGの作成・変更、Trust StoreのCAバンドル読み取りに必要な権限を付けます。初回にELB用サービスリンクロールが必要なアカウントでは、その作成権限も必要です。

## デプロイ

本番では、[計算・配信インスタンスの分離](../infra/split/README.md) に従って配信EC2を起動します。アプリの配備は GitHub Actions から AWS OIDC と SSM を経由して実行します。配信EC2のローカルでヘルスチェックを確認します。

```sh
systemctl is-active tokyo-frame-mirror tokyo-regional-api
curl --fail http://127.0.0.1:8765/health
curl --fail http://127.0.0.1:8765/ready
```

ALBの443/TCPは任意の送信元 IPv4 から受け付けます。リクエストには信頼済みのクライアント証明書が必要です。EC2の既存SGは8765/TCPの広い許可がないものを指定します。CloudFormationはALBのSGからの8765/TCPだけを追加します。以下の変数には実環境の値を指定します。スタック名はTrust Store名に使うため32文字以内です。

```sh
aws cloudformation deploy --stack-name "$stack" \
  --template-file infra/regional-api/alb.yaml \
  --parameter-overrides VpcId="$vpc" PublicSubnets="$public_subnets_csv" \
    BackendInstance="$instance" BackendSecurityGroup="$backend_sg" \
    ServerCertificateArn="$server_acm_arn" ClientCaBucket="$ca_bucket" \
    ClientCaKey="$ca_key" AllowedClientCidr=0.0.0.0/0
```

EC2のAZに既存の公開サブネットがなければ、`TargetAzPublicSubnetCidr`、`TargetAvailabilityZone`、`PublicRouteTableId` を追加指定できます。スタックは未使用CIDRにALB用サブネットを作り、指定した既存の公開ルートテーブルに関連付けます。この場合は `PublicSubnets` に別AZの既存公開サブネットを1つ以上指定します。

公開DNS名用のサーバー証明書は、既存のmTLSリスナーにSNI用として追加します。証明書はリスナーと同一リージョンのACMに登録します。インポート済み証明書は期限前に同じARNへ再インポートして更新できます。証明書の秘密鍵はGitの外で管理します。

```sh
aws cloudformation deploy --stack-name tokyo-regional-api-dns-certificate \
  --template-file infra/regional-api/listener-certificate.yaml \
  --parameter-overrides ListenerArn="$listener_arn" CertificateArn="$dns_acm_arn"
curl --fail --cacert "$server_ca" --cert "$client_cert" --key "$client_key" \
  "https://${alb_dns}/v1/snapshots"
```

追加の管理回線は、送信元 IPv4 の `/32` を個別の CloudFormation スタックで許可します。この設定は TCP 443 の到達性を追加し、クライアント証明書の検証は既存の mTLS リスナーが行います。

```sh
aws cloudformation deploy --stack-name "$client_ingress_stack" \
  --template-file infra/regional-api/client-ingress.yaml \
  --parameter-overrides EdgeSecurityGroupId="$edge_sg" ClientCidr="$client_ipv4_cidr"
```

外部からの疎通確認には `GET /v1/snapshots` を使用します。`/health` は配信ホスト内部のヘルスチェックです。

iOSでは `URLSession` のクライアント証明書チャレンジに端末固有の `SecIdentity` を渡し、サーバー証明書は通常のホスト名・信頼チェーン検証を通します。[URLSessionの認証チャレンジ](https://developer.apple.com/documentation/foundation/urlsessiondelegate/urlsession(_:didreceive:completionhandler:))

## 照明と任意の集計

`GET /v1/lighting/slots` で、配信済みのベイク時刻を取得できます。環境格子の
30分スロットとは別の一覧です。PLATEAUのメッシュと建物・地面の照明テクスチャは
EC2 APIから返ります。 [照明のクライアント契約](api.md#baked-lighting-textures)

任意の `POST /v1/telemetry` は、同じ証明書で認証し、利用者が明示同意した
位置・ルート検索の報告だけを受け付けます。端末側で2 km格子に変換し、
集計キーのみをAurora DSQLに書き込みます。 [集計APIのクライアント契約](api.md#optional-location-and-route-search-telemetry)
