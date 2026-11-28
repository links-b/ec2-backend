#!/usr/bin/env bash
# Preserve other bucket grants on the VPC's existing S3 endpoint.
set -euo pipefail
endpoint=$1
archive=$2
compute_role=$3
serve_role=$4
deploy_bucket=$5
bootstrap_bucket=$6
[[ "$endpoint" =~ ^vpce-[0-9a-f]+$ ]]
for bucket in "$archive" "$deploy_bucket" "$bootstrap_bucket"; do
  [[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
done
for role in "$compute_role" "$serve_role"; do
  [[ "$role" =~ ^arn:aws:iam::[0-9]{12}:role/.+$ ]]
done
policy=$(mktemp)
trap 'unlink "$policy"' EXIT
aws ec2 describe-vpc-endpoints --vpc-endpoint-ids "$endpoint" \
  --query 'VpcEndpoints[0].PolicyDocument' --output text |
  jq --arg bucket "arn:aws:s3:::$archive" --arg compute "$compute_role" --arg serve "$serve_role" \
     --arg deploy "arn:aws:s3:::$deploy_bucket/releases/*" \
     --arg ingest "arn:aws:s3:::$bootstrap_bucket/incoming" '
    def grant($sid; $action; $resource; $role): {
      Sid:$sid, Effect:"Allow", Principal:"*", Action:$action, Resource:$resource,
      Condition:{ArnEquals:{"aws:PrincipalArn":$role}}
    };
    [
      (grant("RegionalFramesList"; "s3:ListBucket"; $bucket; [$compute, $serve])
       | .Condition.StringLike["s3:prefix"] = "frames/*"),
      grant("RegionalFramesRead"; "s3:GetObject"; ($bucket + "/frames/*"); [$compute, $serve]),
      grant("RegionalFramesPublish"; ["s3:PutObject", "s3:AbortMultipartUpload"]; ($bucket + "/frames/*"); $compute),
      grant("ReadRegionalBackendDeploymentFromServe"; "s3:GetObject"; $deploy; $serve),
      grant("ReadRegionalApiBootstrapFromServe"; "s3:GetObject"; ($ingest + "/bootstrap/serve/*"); $serve),
      grant("ReadRegionalStaticFromServe"; "s3:GetObject";
        [($ingest + "/static/map/*"), ($ingest + "/static/routing/*")]; $serve)
    ] as $added
    | ($added | map(.Sid)) as $sids
    | .Statement |= (map(.Sid as $sid | select($sids | index($sid) | not)) + $added)
  ' > "$policy"
aws ec2 modify-vpc-endpoint --vpc-endpoint-id "$endpoint" --policy-document "file://$policy"
