#!/usr/bin/env bash
set -euo pipefail
stack=${1:?specify the CFD stack name}
state=${2:?use true or false}
[[ "$state" == true || "$state" == false ]]
temporary=$(mktemp -d)
trap 'find "$temporary" -depth -delete' EXIT
aws cloudformation describe-stacks --stack-name "$stack" --query 'Stacks[0].Parameters' --output json \
    >"$temporary/parameters.json"
if [[ "$state" == true ]]; then
    # Count every configured encoder mapping, including a paused consumer that
    # can be re-enabled, and fail if any mapping has an unknown maximum.
    limit=$(aws lambda get-account-settings --query 'AccountLimit.UnreservedConcurrentExecutions' --output text)
    maximum=$(jq -er '.[] | select(.ParameterKey=="MaximumWorkers") | .ParameterValue' "$temporary/parameters.json")
    encoder=$(aws lambda list-event-source-mappings --function-name tokyo-lighting-encoder --output json |
        jq -er '
            .EventSourceMappings | if length > 0 and all(.[]; (.ScalingConfig.MaximumConcurrency |
                    type == "number")) then map(.ScalingConfig.MaximumConcurrency) | add else error("Missing bounded encoder mapping") end')
    [[ "$limit" =~ ^[0-9]+$ && "$maximum" =~ ^[0-9]+$ && "$encoder" =~ ^[0-9]+$ ]]
    if ((limit - maximum - encoder < 62)); then
        printf 'Capacity check failed. %s available - %s encoder - %s CFD would leave fewer than 62 regular slots.\n' \
            "$limit" "$encoder" "$maximum" >&2
        exit 1
    fi
    printf 'Regular Lambda headroom after activation: %s\n' "$((limit - maximum - encoder))"
fi
jq --arg value "$state" 'map(if .ParameterKey == "EnableWorker" then {ParameterKey, ParameterValue:$value}
    else {ParameterKey, UsePreviousValue:true} end)' "$temporary/parameters.json" >"$temporary/update.json"
aws cloudformation update-stack --stack-name "$stack" --use-previous-template --capabilities CAPABILITY_IAM \
    --parameters "file://$temporary/update.json"
