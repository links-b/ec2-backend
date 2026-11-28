# Regional catalog Lambda

The existing ALB sends these exact GET paths to the `live` Lambda alias when the
catalog rule is enabled.

- `/v1/grid`
- `/v1/osm/tiles`
- `/v1/plateau/tiles`

The HTTPS listener applies its existing mTLS and WAF policies before routing.
The standard `/v1/*` listener rule remains on the serving EC2. Neither a function
URL nor an API Gateway endpoint is created. The function policy binds ELB
invocations to the exact target-group ARN and account, and the target group enables
multi-value request and response headers.

The serving host publishes the two map catalogs together to
`catalogs/v1/current.json` over its private S3 Gateway Endpoint. The function reads
that one object over TLS with a dedicated read-only role and Lambda-managed
networking. The bucket blocks public access and versions catalog updates.
The 256 MiB function has a five-second timeout and five reserved concurrent
executions. Logs are retained in CloudWatch for 14 days.
ALB accepts up to 1 MB for the whole Lambda response envelope. The application
validates a smaller bound to leave room for headers and JSON encoding.
[AWS ALB Lambda targets](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html)

## Bootstrap and rollout

1. Deploy `aws.yaml` with `RouteStage=off` and `RegisterLambdaTarget=false`. Pass
   the existing listener, serving role, S3 endpoint and GitHub OIDC provider.
   CloudFormation creates an empty target group first so the exact Lambda
   invocation permission exists before target registration.
2. Run `allow-serving-s3.sh <endpoint-id> <catalog-bucket> <serving-role-arn>`.
   Install the serving catalog publisher and seed the current map envelopes.
3. Set the GitHub Variables `CATALOG_DEPLOY_ROLE_ARN`, `CATALOG_FUNCTION_NAME` and
   `CATALOG_TARGET_GROUP_ARN` from the stack outputs. The workflow builds the
   function from protected main, invokes the unpublished candidate for all three
   routes, and publishes a version before moving the `live` alias. Its role can
   update only the catalog function and alias.
4. Deploy the existing ALB stack with `RegionalApiRulePriority=100`. Confirm that
   its catch-all rule still uses the same EC2 target group and all public mTLS
   calls remain successful.
5. In the catalog stack set `RegisterLambdaTarget=true` and keep
   `RouteStage=off` until AWS reports that the alias registration exists. Then
   set `RouteStage=pilot` and test the same mTLS GET requests with and without
   the `X-Regional-Catalog-Pilot: lambda-v1` header. The pilot header selects a
   route after the normal listener authentication and WAF. Check payload parity,
   normal query errors, and that requests without a client certificate cannot
   reach either target.
6. Set `RouteStage=live` after those checks. Verify the exact three paths and an
   EC2-only path such as `/v1/snapshots`. To roll back, set `RouteStage=off` to
   remove the catalog listener rule and resume serving all paths from EC2.
