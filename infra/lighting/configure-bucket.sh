#!/usr/bin/env bash
# Add lighting controls while preserving unrelated ingest policies and lifecycle rules.
set -euo pipefail

bucket=${1:?existing ingest bucket}
bake_role=${2:?exact bake EC2 role ARN}
endpoint=${3:?private S3 gateway endpoint ID}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

aws s3api get-bucket-policy --bucket "$bucket" --query Policy --output text >"$work/bucket.json"
resource="arn:aws:s3:::$bucket/incoming/static/lighting/*"
jq --arg bake "$bake_role" --arg endpoint "$endpoint" --arg resource "$resource" '
  .Statement |= (map(select(.Sid != "OnlyLightingBakePublishes" and .Sid != "RequirePrivateLightingPublishEndpoint")) +
  [
    {Sid:"OnlyLightingBakePublishes",Effect:"Deny",Principal:"*",Action:["s3:PutObject","s3:AbortMultipartUpload"],
      Resource:$resource, Condition:{ArnNotEquals:{"aws:PrincipalArn":$bake}}},
    {Sid:"RequirePrivateLightingPublishEndpoint",Effect:"Deny",Principal:"*",Action:["s3:PutObject","s3:AbortMultipartUpload"],
      Resource:$resource, Condition:{StringNotEquals:{"aws:SourceVpce":$endpoint}}}
  ])' "$work/bucket.json" >"$work/policy.json"
aws s3api put-bucket-policy --bucket "$bucket" --policy "file://$work/policy.json"

aws s3api get-bucket-lifecycle-configuration --bucket "$bucket" >"$work/lifecycle.json"
jq '.Rules |= (map(select(.ID != "ExpirePriorLightingReleases")) + [
  {ID:"ExpirePriorLightingReleases",Status:"Enabled",Filter:{Prefix:"incoming/static/lighting/releases/"},
    Expiration:{Days:7},AbortIncompleteMultipartUpload:{DaysAfterInitiation:1}}
]) | {Rules}' "$work/lifecycle.json" >"$work/retention.json"
aws s3api put-bucket-lifecycle-configuration --bucket "$bucket" \
    --lifecycle-configuration "file://$work/retention.json"
