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
  jq --arg prefix "arn:aws:s3:::$bucket" --arg role "$writer" '
    .Statement |= (map(select(.Sid != "PublishRegionalCatalogEnvelope")) + [{
      Sid:"PublishRegionalCatalogEnvelope", Effect:"Allow", Principal:"*", Action:"s3:PutObject",
      Resource:[$prefix + "/catalogs/v1/current.json", $prefix + "/snapshots/v1/current.json",
                $prefix + "/assets/v1/*/index.json", $prefix + "/assets/v1/*/plans.pack",
                $prefix + "/assets/v1/*/overview.pack"], Condition:{ArnEquals:{"aws:PrincipalArn":$role}}
    }])' > "$policy"
aws ec2 modify-vpc-endpoint --vpc-endpoint-id "$endpoint" --policy-document "file://$policy"
