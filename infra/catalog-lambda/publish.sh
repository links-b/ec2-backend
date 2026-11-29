#!/usr/bin/env bash
set -euo pipefail
: "${CATALOG_DEPLOY_ROLE_ARN:?}"
: "${CATALOG_FUNCTION_NAME:?}"
: "${CATALOG_TARGET_GROUP_ARN:?}"
remote="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git"
if [[ $(git ls-remote "$remote" refs/heads/main | cut -f1) != "$GITHUB_SHA" ]]; then exit 0; fi
dir=$(mktemp -d)
trap 'find "$dir" -depth -delete' EXIT
curl -fsS --retry 2 -H "Authorization: Bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
  "${ACTIONS_ID_TOKEN_REQUEST_URL}&audience=sts.amazonaws.com" | jq -erj .value > "$dir/oidc"
aws sts assume-role-with-web-identity --role-arn "$CATALOG_DEPLOY_ROLE_ARN" \
  --role-session-name "catalog-$GITHUB_RUN_ID" --web-identity-token "file://$dir/oidc" \
  --duration-seconds 900 > "$dir/credentials"
AWS_ACCESS_KEY_ID=$(jq -er '.Credentials.AccessKeyId' "$dir/credentials")
AWS_SECRET_ACCESS_KEY=$(jq -er '.Credentials.SecretAccessKey' "$dir/credentials")
AWS_SESSION_TOKEN=$(jq -er '.Credentials.SessionToken' "$dir/credentials")
for credential in "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$AWS_SESSION_TOKEN"; do
  printf '::add-mask::%s\n' "$credential"
done
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
fn=$CATALOG_FUNCTION_NAME
zip=$1
digest=$(openssl dgst -sha256 -binary "$zip" | openssl base64 -A)
aws lambda get-alias --function-name "$fn" --name live > "$dir/live.json"
aws lambda get-function-configuration --function-name "$fn" > "$dir/config.json"
memory=$(jq -er .MemorySize "$dir/config.json")
active_description=$(jq -r .Description "$dir/live.json")
description="sha256:$digest;memory:$memory"
if [[ $active_description == "$description" ]]; then
  echo "Catalog Lambda artifact is already active"
  exit 0
fi
if [[ $(jq -er .CodeSha256 "$dir/config.json") != "$digest" ]]; then
  aws lambda update-function-code --function-name "$fn" --zip-file "fileb://$zip" >/dev/null
fi
aws lambda wait function-updated-v2 --function-name "$fn"
slot=""
tile=""
for path in /v1/grid /v1/osm/tiles /v1/plateau/tiles /v1/snapshots /v1/snapshot \
  /v1/plateau/buildings /v1/plateau/mesh /v1/places/search; do
  jq -n --arg path "$path" --arg target "$CATALOG_TARGET_GROUP_ARN" --arg slot "$slot" --arg tile "$tile" '
    {path:$path,httpMethod:"GET",requestContext:{elb:{targetGroupArn:$target}},
     multiValueHeaders:{"x-amzn-mtls-clientcert-leaf":["-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----"]},
     multiValueQueryStringParameters:(if $path == "/v1/snapshot" then {slot:[$slot]}
       elif $path == "/v1/plateau/buildings" then {tile:[$tile]}
       elif $path == "/v1/plateau/mesh" then {tile:[$tile],lod:["overview"]}
       elif $path == "/v1/places/search" then {q:["%E6%9D%B1%E4%BA%AC%E9%A7%85"],limit:["2"]} else {} end),
     isBase64Encoded:false,body:""}' > "$dir/event"
  aws lambda invoke --function-name "$fn" --payload "fileb://$dir/event" "$dir/response" > "$dir/invoke.json"
  if ! jq -e 'has("FunctionError") | not' "$dir/invoke.json" >/dev/null ||
     ! jq -e '.statusCode == 200' "$dir/response" >/dev/null; then
    printf 'Candidate failed for %s: ' "$path" >&2
    jq -c '{status:.statusCode, errorType:.errorType}' "$dir/response" >&2
    exit 1
  fi
  if [[ $path == /v1/plateau/buildings || $path == /v1/plateau/mesh ]]; then
    jq -er '.isBase64Encoded and .multiValueHeaders["Content-Encoding"] == ["gzip"] and
             (.body | startswith("H4sI"))' "$dir/response" >/dev/null
  else
    jq -e '.body | fromjson | type == "object"' "$dir/response" >/dev/null
  fi
  if [[ $path == /v1/plateau/tiles ]]; then
    tile=$(jq -er '.body | fromjson | .tiles[0].id | select(test("^[0-9]{8}$"))' "$dir/response")
  elif [[ $path == /v1/snapshots ]]; then
    slot=$(jq -er '.body | fromjson | .slots_utc | select(length == 48) | .[0]' "$dir/response")
  elif [[ $path == /v1/places/search ]]; then
    jq -e '.body | fromjson | .source.name == "Amazon Location Service" and
      (.features | length == 1 and .[0].properties.category == "railway/station")' "$dir/response" >/dev/null
  elif [[ $path == /v1/snapshot ]]; then
    jq -e --arg slot "$slot" '.body | fromjson | .slot_utc == $slot and (.wind_model | type == "object")' \
      "$dir/response" >/dev/null
  fi
  echo "Verified candidate $path"
done
aws lambda get-function-configuration --function-name "$fn" > "$dir/config.json"
[[ $(jq -er .MemorySize "$dir/config.json") == "$memory" ]]
config_revision=$(jq -er .RevisionId "$dir/config.json")
version=$(aws lambda publish-version --function-name "$fn" --code-sha256 "$digest" \
  --revision-id "$config_revision" --query Version --output text)
revision=$(jq -er .RevisionId "$dir/live.json")
aws lambda update-alias --function-name "$fn" --name live --function-version "$version" \
  --description "$description" --revision-id "$revision" >/dev/null
echo "Activated catalog Lambda version $version"
