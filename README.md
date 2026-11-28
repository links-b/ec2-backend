# Tokyo EC2 backend

首都圏の1 m格子を30分ごとに計算・保存し、指定した範囲の紫外線到達率、直達日射、鉛直風速を配信します。

- `scripts/ec2_*.py` にCPUワーカー、Zstandard格子形式、S3取り込み、入力収集、容量検証、読み取りAPIがあります。同じディレクトリに計算と入力収集の依存モジュールがあります。
- `infra/ec2/` にEC2の定期計算・取り込み・検証ユニット、`infra/collector/` に作業ホスト側の収集ユニットがあります。
- `infra/regional-api/` にALBのmTLS、WAF、セキュリティグループのCloudFormationとAPIのsystemdユニットがあります。
- [保存形式](docs/ec2-regional-storage.md)・[配信APIとAWS設定](docs/ec2-regional-api.md)

Python環境は `uv` と `uv.lock` で管理します。

```sh
uv sync --locked
PYTHONPATH=scripts uv run --no-sync python -m unittest discover -s tests
```

EC2では `scripts/` のPythonファイルを `/srv/tokyo-compute/scripts/` に配置します。ユニットは既存のPythonランタイムと依存パッケージを `/srv/tokyo-compute/runtime` と `/srv/tokyo-compute/site` から読み込みます。PLATEAUモデルには `public/plateau/`、観測・気象入力には `inputs/` を使います。検証ユニットは `tokyo-cpu-zstd24h-audit@<終了枠UTC>.service` の形式で対応する入力フォルダを指定します。

親の `taiga-poc-workspace/` では、このリポジトリを `ec2-backend/` サブモジュールとして配置します。従来のビューアとデータ収集は親の作業ディレクトリを使います。収集用の独立環境には `uv sync --locked --extra collector` を使います。親の仮想環境で共有する場合は、収集コードの依存パッケージを用意してください。収集ユニットはこの配置を前提とし、既存の `data/` に入力と状態を保持します。

[GitHub ActionsとSSMの配備手順](docs/deploy.md)

生成データと証明書の鍵はGitの外で管理します。
