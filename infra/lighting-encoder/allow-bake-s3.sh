#!/usr/bin/env bash
set -euo pipefail
endpoint=$1
bucket=$2
writer=$3
[[ "$endpoint" =~ ^vpce-[0-9a-f]+$ ]]
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
[[ "$writer" =~ ^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$ ]]
policy=$(mktemp)
trap 'unlink "$policy"' EXIT
aws ec2 describe-vpc-endpoints --vpc-endpoint-ids "$endpoint" --query 'VpcEndpoints[0].PolicyDocument' --output text |
jq --arg base "arn:aws:s3:::$bucket" --arg role "$writer" '
  .Statement |= (map(select(.Sid != "SubmitLightingEncodeJobs" and .Sid != "ReadLightingEncodeResults" and .Sid != "ListLightingEncodeResults")) +
    [{Sid:"SubmitLightingEncodeJobs",Effect:"Allow",Principal:"*",Action:"s3:PutObject",Resource:($base+"/v1/jobs/*"),
      Condition:{ArnEquals:{"aws:PrincipalArn":$role}}},
     {Sid:"ReadLightingEncodeResults",Effect:"Allow",Principal:"*",Action:"s3:GetObject",Resource:($base+"/v1/results/*"),
      Condition:{ArnEquals:{"aws:PrincipalArn":$role}}},
     {Sid:"ListLightingEncodeResults",Effect:"Allow",Principal:"*",Action:"s3:ListBucket",Resource:$base,
      Condition:{ArnEquals:{"aws:PrincipalArn":$role},StringLike:{"s3:prefix":"v1/results/*"}}}])' > "$policy"
aws ec2 modify-vpc-endpoint --vpc-endpoint-id "$endpoint" --policy-document "file://$policy"
