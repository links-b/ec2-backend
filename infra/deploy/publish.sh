#!/usr/bin/env bash
set -euo pipefail
: "${DEPLOY_ROLE_ARN:?Set the repository variable DEPLOY_ROLE_ARN}" "${DEPLOY_BUCKET:?Set the repository variable DEPLOY_BUCKET}"
: "${DEPLOY_INSTANCE_ID:?Set DEPLOY_INSTANCE_ID}" "${DEPLOY_SSM_DOCUMENT:?Set DEPLOY_SSM_DOCUMENT}"
source_url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git"
main_revision=$(git ls-remote "$source_url" refs/heads/main | cut -f1)
if [[ "$main_revision" != "$GITHUB_SHA" ]]; then
  echo "A newer main commit is available. Skipping this release."
  exit 0
fi
temp=$(mktemp -d)
trap 'find "$temp" -depth -delete' EXIT
curl -fsS --retry 2 -H "Authorization: Bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
  "${ACTIONS_ID_TOKEN_REQUEST_URL}&audience=sts.amazonaws.com" | jq -erj '.value' > "$temp/oidc"
aws sts assume-role-with-web-identity --role-arn "$DEPLOY_ROLE_ARN" --role-session-name "github-$GITHUB_RUN_ID" \
  --web-identity-token "file://$temp/oidc" --duration-seconds 900 --output json > "$temp/credentials"
AWS_ACCESS_KEY_ID=$(jq -er '.Credentials.AccessKeyId' "$temp/credentials")
AWS_SECRET_ACCESS_KEY=$(jq -er '.Credentials.SecretAccessKey' "$temp/credentials")
AWS_SESSION_TOKEN=$(jq -er '.Credentials.SessionToken' "$temp/credentials")
for credential in "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$AWS_SESSION_TOKEN"; do
  printf '::add-mask::%s\n' "$credential"
done
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
release="$GITHUB_SHA-$GITHUB_RUN_NUMBER-$GITHUB_RUN_ATTEMPT"
key="releases/$release.tar.gz"
checksum=$(sha256sum "$1" | cut -d ' ' -f1)
aws s3api put-object --bucket "$DEPLOY_BUCKET" --key "$key" --body "$1" --if-none-match '*' >/dev/null
parameters=$(jq -n --arg release "$release" --arg checksum "$checksum" '{release:[$release], checksum:[$checksum]}')
instances=("$DEPLOY_INSTANCE_ID")
if [[ -n "${DEPLOY_SERVE_INSTANCE_ID:-}" ]]; then
  instances+=("$DEPLOY_SERVE_INSTANCE_ID")
fi
command=$(aws ssm send-command --document-name "$DEPLOY_SSM_DOCUMENT" --instance-ids "${instances[@]}" \
  --parameters "$parameters" --timeout-seconds 120 --query Command.CommandId --output text)
echo "SSM Command ID  $command"
declare -A finished=()
for _ in $(seq 1 78); do
  for instance in "${instances[@]}"; do
    [[ -z "${finished[$instance]:-}" ]] || continue
    if aws ssm get-command-invocation --command-id "$command" --instance-id "$instance" > "$temp/invocation" 2>"$temp/wait-error"; then
      status=$(jq -er .Status "$temp/invocation")
      case "$status" in
        Success)
          echo "$instance deployed"
          jq -r .StandardOutputContent "$temp/invocation"
          finished[$instance]=yes
          ;;
        Pending|InProgress|Delayed|Cancelling) ;;
        *)
          echo "$instance deployment failed" >&2
          jq -r '.Status, .StandardOutputContent, .StandardErrorContent' "$temp/invocation" >&2
          exit 1
          ;;
      esac
    elif ! grep -q InvocationDoesNotExist "$temp/wait-error"; then
      cat "$temp/wait-error" >&2
      exit 1
    fi
  done
  if (( ${#finished[@]} == ${#instances[@]} )); then
    if [[ -n "${DEPLOY_BAKE_INSTANCE_ID:-}" ]]; then
      jq -cn --arg release "$release" --arg checksum "$checksum" '{release:$release, checksum:$checksum}' > "$temp/bake-current.json"
      aws s3api put-object --bucket "$DEPLOY_BUCKET" --key deployment/bake-current.json \
        --body "$temp/bake-current.json" --content-type application/json >/dev/null
      echo "Published $release for adoption at the next scheduled lighting bake."
    fi
    exit 0
  fi
  sleep 10
done
echo "Timed out waiting for the EC2 deployment." >&2
exit 1
