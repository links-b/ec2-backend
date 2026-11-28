#!/usr/bin/env bash
# Add artifact reads to an existing restricted S3 gateway endpoint.
set -euo pipefail
endpoint=$1
bucket=$2
instance_role=$3
[[ "$endpoint" =~ ^vpce-[0-9a-f]+$ ]]
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
[[ "$instance_role" =~ ^arn:aws:iam::[0-9]{12}:role/.+$ ]]
policy=$(mktemp)
trap 'unlink "$policy"' EXIT
aws ec2 describe-vpc-endpoints --vpc-endpoint-ids "$endpoint" \
  --query 'VpcEndpoints[0].PolicyDocument' --output text |
  jq --arg resource "arn:aws:s3:::$bucket/releases/*" --arg role "$instance_role" '
    .Statement |= (map(select(.Sid != "ReadRegionalBackendDeployment")) + [{
      Sid:"ReadRegionalBackendDeployment", Effect:"Allow", Principal:"*", Action:"s3:GetObject",
      Resource:$resource, Condition:{ArnEquals:{"aws:PrincipalArn":$role}}
    }])
  ' > "$policy"
aws ec2 modify-vpc-endpoint --vpc-endpoint-id "$endpoint" --policy-document "file://$policy"
