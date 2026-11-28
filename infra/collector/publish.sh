#!/usr/bin/env bash
set -euo pipefail
: "${DEPLOY_COLLECTOR_ROLE_ARN:?}" "${DEPLOY_COLLECTOR_INSTANCE_ID:?}" "${DEPLOY_BUCKET:?}"
source_url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git"
main_revision=$(git ls-remote "$source_url" refs/heads/main | cut -f1)
if [[ "$main_revision" != "$GITHUB_SHA" ]]; then
  printf '%s\n' 'A newer main commit is available. Skipping this collector release.'
  exit 0
fi
temp=$(mktemp -d)
trap 'find "$temp" -depth -delete' EXIT
curl -fsS --retry 2 -H "Authorization: Bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
  "${ACTIONS_ID_TOKEN_REQUEST_URL}&audience=sts.amazonaws.com" | jq -erj '.value' > "$temp/oidc"
aws sts assume-role-with-web-identity --role-arn "$DEPLOY_COLLECTOR_ROLE_ARN" --role-session-name "collector-$GITHUB_RUN_ID" \
  --web-identity-token "file://$temp/oidc" --duration-seconds 900 --output json > "$temp/credentials"
AWS_ACCESS_KEY_ID=$(jq -er '.Credentials.AccessKeyId' "$temp/credentials")
AWS_SECRET_ACCESS_KEY=$(jq -er '.Credentials.SecretAccessKey' "$temp/credentials")
AWS_SESSION_TOKEN=$(jq -er '.Credentials.SessionToken' "$temp/credentials")
for credential in "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$AWS_SESSION_TOKEN"; do
  printf '::add-mask::%s\n' "$credential"
done
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
release="$GITHUB_SHA-$GITHUB_RUN_NUMBER-$GITHUB_RUN_ATTEMPT"
artifact="$temp/collector.tar.gz"
tar --exclude=__pycache__ -czf "$artifact" scripts pyproject.toml uv.lock .python-version
checksum=$(sha256sum "$artifact" | cut -d ' ' -f1)
aws s3api put-object --bucket "$DEPLOY_BUCKET" --key "releases/collector/$release.tar.gz" \
  --body "$artifact" --if-none-match '*' >/dev/null
parameters=$(jq -n --arg release "$release" --arg checksum "$checksum" '{release:[$release], checksum:[$checksum]}')
command=$(aws ssm send-command --document-name TokyoCollectorDeploy --instance-ids "$DEPLOY_COLLECTOR_INSTANCE_ID" \
  --parameters "$parameters" --timeout-seconds 120 --query Command.CommandId --output text)
printf 'Collector command %s\n' "$command"
for _ in $(seq 1 78); do
  if aws ssm get-command-invocation --command-id "$command" --instance-id "$DEPLOY_COLLECTOR_INSTANCE_ID" \
    > "$temp/invocation" 2> "$temp/wait-error"; then
    status=$(jq -er .Status "$temp/invocation")
    case "$status" in
      Success) jq -r .StandardOutputContent "$temp/invocation"; exit 0 ;;
      Pending|InProgress|Delayed|Cancelling) ;;
      *) jq -r '.Status, .StandardOutputContent, .StandardErrorContent' "$temp/invocation" >&2; exit 1 ;;
    esac
  elif ! grep -q InvocationDoesNotExist "$temp/wait-error"; then
    cat "$temp/wait-error" >&2
    exit 1
  fi
  sleep 10
done
printf '%s\n' 'Timed out waiting for the collector deployment.' >&2
exit 1
