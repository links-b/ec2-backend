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
   function from protected main, invokes the unpublished candidate for the catalog paths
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
   EC2-only path such as `/v1/samples`. To roll back, set `RouteStage=off` to
   remove the catalog listener rule and resume serving all paths from EC2.


## Environmental snapshot catalog

The serving EC2 projects the 48 contiguous, locally activated raster slots to
`snapshots/v1/current.json` after mirroring. The same publisher role and private
S3 endpoint write the exact key. Lambda verifies the S3 SHA-256 and rejects
partial or stale manifests before answering `/v1/snapshots` and `/v1/snapshot`.
Large environmental bodies continue to use the existing API target.

Apply the stack and endpoint policy before the first publish. The catalog
deployment must pass its candidate probes for all 48 slots plus provenance for
the latest slot before updating the live alias. Set `SnapshotRouteStage=pilot`
to test on the existing listener with `X-Regional-Snapshot-Pilot: lambda-v1`.
Set it to `live` after normal and conditional tests and use `off` to route both
methods back to EC2 independently of the other catalogs. During a half-hour
rollover the catalog can lag raster activation by the mirror polling interval
and a three-second Lambda cache. Clients should refresh the list after a 404
on a slot that aged out.

`CatalogConcurrency` sets an optional reservation. Zero uses the regional
unreserved pool, which made 110 concurrency units available during the November
29 Tokyo load test. AWS accounts share this pool across unreserved functions.
To isolate more capacity later, request account quota headroom before moving
the function back to a reservation. Monitor `Throttles` and p95 duration.
`CatalogMemoryMiB` sets both memory and CPU allocation. Apply a change to the
stack before re-running the protected deployment, which verifies the selected
configuration and pins it in the next immutable version. The stack adds a
two-of-three-minute alarm on function throttles.

## PLATEAU footprint and overview payloads

The isolated serving publisher puts two checksum-addressed packs plus their
index in the private catalog bucket. Lambda makes one bounded S3 range read
for a validated tile and preserves the original gzip bytes and ETag. An
ETag match returns 304 without fetching the range. Candidate health checks
require both gzip asset responses before promotion.

Apply the stack and endpoint changes, then publish the current release's
assets from the serving host. Set `AssetRouteStage=pilot` to test the
authenticated `X-Regional-Asset-Pilot: lambda-v1` requests for
`/v1/plateau/buildings` and `/v1/plateau/mesh?lod=overview`. Compare
raw payload, encoding, ETag, and 304 responses with direct EC2 results.
Use `live` after parity and `off` to return both requests to EC2.
The listener leaves full PLATEAU meshes and larger raster or lighting
payloads on the streaming EC2 API.

The bucket policy protects committed pack keys and their versions from direct
deletion. S3 retains the current generation and expires noncurrent versions
through lifecycle policy. Review references before retiring a published pack.

## Amazon Location search

The exact GET search rule uses the same listener and verified client identity.
The Lambda execution role can invoke SearchText, Geocode, and SearchNearby on
the regional Places provider. Requests use the SDK's signed calls and
single-use results. The normal release job probes the candidate before alias
promotion. Set `SearchRouteStage=pilot` with the
`X-Regional-Search-Pilot: location-v2` header to test a real client before
`live`. Set `SearchRouteStage=off` to restore the EC2 OSM search.
