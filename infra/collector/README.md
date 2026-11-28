# AWS source ingestion

The source collector runs on a dedicated AL2023 t3.medium in an Internet-routed subnet with encrypted gp3, IMDSv2 and no inbound security group rules. A public IPv4 provides outbound HTTPS to Open-Meteo, NOAA Himawari storage, Hugging Face, and the locked package index. AWS Systems Manager is the administration channel. Compute, raster transport, serving, and baking use the private subnet. SSM authenticates through the VPC interface endpoint. Uploads use the instance role. [AWS Internet gateway](https://docs.aws.amazon.com/vpc/latest/userguide/working-with-igw.html) · [Systems Manager endpoints](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html)

The weather service refreshes the JMA MSM weather grid and constructs the Himawari cloud texture on EC2. It uses the instance role to write the two fixed S3 weather keys. Each source retries separately. The service preserves the latest cached grid when the upstream source is unavailable. It retains 25 hours of local satellite texture history. Production compute uses the private S3 endpoint to consume fresh data.

The historical service selects complete, aligned slots from the published Hugging Face dataset at an immutable commit. It streams and SHA-256 checks each bounded shard, validates against a server-side checksum on upload, and writes the slot index after all shard uploads. A local EC2 state file and the S3 index make processing resumable. Staging expires after two days. The compute worker independently checks and expands downloaded archives.

## Deployment

Build an operator package from a reviewed backend Git revision. The package contains scripts and the uv lock. EC2 installs pinned uv and locked dependencies.

```sh
tar -czf collector.tar.gz scripts infra/collector pyproject.toml uv.lock .python-version
digest=$(sha256sum collector.tar.gz | cut -d' ' -f1)
aws s3api put-object --bucket "$INGEST_BUCKET" \
  --key "incoming/bootstrap/collector/$digest.tar.gz" --body collector.tar.gz
aws cloudformation deploy --stack-name tokyo-source-collector \
  --template-file infra/collector/aws.yaml --capabilities CAPABILITY_IAM \
  --parameter-overrides "VpcId=$VPC" "EgressSubnet=$EGRESS_SUBNET" \
  "SsmEndpointSecurityGroup=$SSM_SG" "Ami=$AL2023_AMI" \
  "IngestBucket=$INGEST_BUCKET" "DeployArtifactBucket=$DEPLOY_BUCKET" "BootstrapDigest=$digest"
```

Add the rule in `history-lifecycle.json` to the ingest bucket configuration while retaining all other lifecycle rules. Enable `tokyo-source-collector@history` via SSM after confirming its initial state. On migration, preseed its `/var/lib/tokyo-collector/data/regional/ec2-history-transfer.json` with slots already present on the compute instance and no pending entry. Weather starts automatically. Confirm both weather objects are fresh and consumed by compute before disabling the old host collectors.

Use SSM to check `journalctl -u tokyo-source-collector@weather` and `journalctl -u tokyo-source-collector@history`. Source updates report genuine download or ingestion errors and retain cached weather when available.

## Routine software releases

A protected main merge starts the `Source collector` GitHub workflow. Its separate OIDC role publishes to `releases/collector/` and sends `TokyoCollectorDeploy` to the exact collector EC2. The document installs locked Python packages, validates imports under the collector UID and activates the release symlink. An activation failure restores the prior version. Operator identities are needed for initial CloudFormation and S3 lifecycle changes.

## Source writer permissions

Run [restrict-ingest-bucket.sh](restrict-ingest-bucket.sh) from the deployment operator environment with the ingest bucket, workshop role ARN, collector role ARN, and the exact active ALB client CA object key. Obtain the collector role from the `tokyo-source-collector` stack's `RoleName` output and the CA key from the ALB stack's `ClientCaKey` parameter.

The script merges changes into the current bucket policy and verifies the result. Preserve bucket-policy updates by running a single operator update at a time. The collector role alone can write or abort multipart uploads to `incoming/weather/` and `incoming/history/`. The workshop role stages bootstrap files, OSM and PLATEAU map inputs, routing files, lighting worker inputs, and the exact active CA object. The lighting output policy keeps its own role and private endpoint requirements.

Verify a subsequent weather publication and private compute intake through the systemd journals. An attempt from the operator role to write to either source prefix must return `AccessDenied`.

The policy denies direct S3 deletion and version deletion for all principals on the weather, history and lighting output prefixes, including the current lighting pointer. S3 Lifecycle continues to expire historical staging and prior lighting releases under the configured rules. Emergency direct deletion requires a reviewed administrator change to the bucket policy. [AWS guidance on Lifecycle and bucket policy](https://docs.aws.amazon.com/AmazonS3/latest/userguide/troubleshoot-lifecycle.html)
