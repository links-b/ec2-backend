#!/usr/bin/env bash
set -euo pipefail
if [[ $# -ne 4 ]]; then
  printf '%s\n' "Usage: $0 BUCKET OPERATOR_ROLE_ARN COLLECTOR_ROLE_ARN ACTIVE_CLIENT_CA_KEY" >&2
  exit 2
fi
bucket=$1
operator=$2
collector=$3
client_ca=$4
role_pattern='^arn:aws:iam::([0-9]{12}):role/[a-zA-Z0-9_+=,.@/-]+$'
[[ $bucket =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]
[[ $operator =~ $role_pattern ]]
account=${BASH_REMATCH[1]}
[[ $collector =~ $role_pattern && ${BASH_REMATCH[1]} == "$account" && $operator != "$collector" ]]
[[ $client_ca =~ ^incoming/[a-zA-Z0-9_-]+/client-ca\.pem$ ]]

scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
owner=(--expected-bucket-owner "$account")
object="arn:aws:s3:::$bucket"
aws s3api get-bucket-policy --bucket "$bucket" "${owner[@]}" --query Policy --output text > "$scratch/current.json"

jq -e --arg object "$object" --arg operator "$operator" --arg collector "$collector" --arg ca "$client_ca" '
  def write_actions: ["s3:PutObject", "s3:AbortMultipartUpload"];
  [
    "incoming/bootstrap/*", "incoming/static/map/*", "incoming/static/routing/*", "incoming/lighting-inputs/*", $ca
  ] | map($object + "/" + .) as $operator_paths |
  ["incoming/weather/*", "incoming/history/*"] | map($object + "/" + .) as $source_paths |
  ($source_paths + [$object + "/incoming/static/lighting/*"]) as $protected_paths |
  input |
  if (.Statement | type != "array" or length == 0) then error("Expected existing bucket policy")
  else
    .Statement |= (
      map(select(.Sid as $sid | [
        "AllowCollectorPutIncoming", "DenyCollectorPutOutsideIncoming",
        "AllowOperatorStaging", "DenyOperatorWritesOutsideStaging",
        "OnlyAwsCollectorPublishesSourceData", "DenyDirectProductionDataDeletion"
      ] | index($sid) == null)) +
      [
        {Sid: "AllowOperatorStaging", Effect: "Allow", Principal: {AWS: $operator},
         Action: write_actions, Resource: $operator_paths},
        {Sid: "DenyOperatorWritesOutsideStaging", Effect: "Deny", Principal: {AWS: $operator},
         Action: write_actions, NotResource: $operator_paths},
        {Sid: "OnlyAwsCollectorPublishesSourceData", Effect: "Deny", Principal: "*",
         Action: write_actions, Resource: $source_paths,
         Condition: {ArnNotEquals: {"aws:PrincipalArn": $collector}}},
        {Sid: "DenyDirectProductionDataDeletion", Effect: "Deny", Principal: "*",
         Action: ["s3:DeleteObject", "s3:DeleteObjectVersion"], Resource: $protected_paths}
      ]
    )
  end
' --null-input "$scratch/current.json" > "$scratch/updated.json"

if ! cmp -s <(jq -Sc . "$scratch/current.json") <(jq -Sc . "$scratch/updated.json"); then
  aws s3api get-bucket-policy --bucket "$bucket" "${owner[@]}" --query Policy --output text > "$scratch/recheck.json"
  cmp <(jq -Sc . "$scratch/current.json") <(jq -Sc . "$scratch/recheck.json")
  aws s3api put-bucket-policy --bucket "$bucket" "${owner[@]}" --policy "file://$scratch/updated.json"
fi
aws s3api get-bucket-policy --bucket "$bucket" "${owner[@]}" --query Policy --output text > "$scratch/observed.json"
cmp <(jq -Sc . "$scratch/updated.json") <(jq -Sc . "$scratch/observed.json")
printf 'Verified ingest writer policy for %s\n' "$bucket"
