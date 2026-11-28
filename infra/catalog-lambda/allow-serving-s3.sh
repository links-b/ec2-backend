#!/usr/bin/env bash
# Add the exact catalog write to the existing EC2 gateway policy.
set -euo pipefail
endpoint=$1
bucket=$2
writer=$3
[[ "$endpoint" =~ ^vpce-[0-9a-f]+$ ]]
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
[[ "$writer" =~ ^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$ ]]
policy=$(mktemp)
trap 'unlink "$policy"' EXIT
aws ec2 describe-vpc-endpoints --vpc-endpoint-ids "$endpoint" \
  --query 'VpcEndpoints[0].PolicyDocument' --output text |
  jq --arg resource "arn:aws:s3:::$bucket/catalogs/v1/current.json" --arg role "$writer" '
    .Statement |= (map(select(.Sid != "PublishRegionalCatalogEnvelope")) + [{
      Sid:"PublishRegionalCatalogEnvelope", Effect:"Allow", Principal:"*", Action:"s3:PutObject",
      Resource:[$resource, ($resource | sub("catalogs/v1/current.json$"; "snapshots/v1/current.json"))], Condition:{ArnEquals:{"aws:PrincipalArn":$role}}
    }])' > "$policy"
aws ec2 modify-vpc-endpoint --vpc-endpoint-id "$endpoint" --policy-document "file://$policy"
