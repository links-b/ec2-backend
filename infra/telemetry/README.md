# Optional anonymous observation counters

The existing mTLS ALB can forward one exact POST to the private regional API.
The device projects positions onto 2 km cells before sending. The API bounds
body reads and applies a separate in-memory rate limit, then drops the
certificate-derived identity and converts the observation into independent
counter keys. The Aurora DSQL writer holds only coarse counters. Aurora DSQL
retains daily Japan-time aggregates and separate origin and destination counts.
The API exposes no readout. [iOS API contract](../../docs/api.md#optional-location-and-route-search-telemetry)

The serving host connects to Aurora DSQL over the cluster-specific interface
endpoint on TCP 5432. The stack attaches a scoped `dsql:DbConnect` grant to the
existing serving IAM role. The cluster rejects SQL from outside the selected
VPC. The database writer executes two vetted routines that enforce bounded
increments and expiry. It has no table read privilege or admin IAM grant.
[Tokyo DSQL availability](https://docs.aws.amazon.com/general/latest/gr/dsql.html) ·
[Cluster-specific PrivateLink](https://docs.aws.amazon.com/aurora-dsql/latest/userguide/privatelink-managing-clusters.html) ·
[DSQL resource policy examples](https://docs.aws.amazon.com/aurora-dsql/latest/userguide/rbp-examples.html)

## Production operation

Production forwards the exact POST through the existing mTLS listener. The
application uses the PrivateLink endpoint's regional DNS record for transport
and the canonical DSQL hostname for TLS verification and token signing. Check
the stack's `EnableIngress` parameter separately from application deployment.
A successful HTTP 202 reports admission to the bounded queue. For a release
probe, verify the corresponding synthetic counter reaches DSQL while ingress is
paused and remove the test rows before reopening it.

## Rollout

1. Apply [aws.yaml](aws.yaml) in `ap-northeast-1` with the existing application's
   VPC, API security group, API role name, dedicated API target group, and HTTPS
   listener. Select private endpoint subnets in the VPC that the service
   supports. Pick an unused priority for the exact POST rule. The stack defaults
   to `EnableIngress=false`.
2. Note the cluster ID, endpoint service name and private endpoint ID. From a
   route inside the VPC, confirm the endpoint is active and private DNS resolves
   its host to the endpoint ENIs. The host is
   `<cluster-id>.<service-identifier>.ap-northeast-1.on.aws`, with
   `<service-identifier>` the final component of `EndpointServiceName`.
   If the canonical private DNS name is unavailable in the VPC, inspect the
   endpoint's regional DNS record with
   `aws ec2 describe-vpc-endpoints --region ap-northeast-1 --vpc-endpoint-ids "$ENDPOINT_ID" --query 'VpcEndpoints[0].DnsEntries[].DnsName'`.
   Use its regional `vpce-….<service-identifier>.ap-northeast-1.vpce.amazonaws.com`
   record in `TOKYO_TELEMETRY_DSQL_ADDRESS`. Keep the canonical cluster hostname in
   `TOKYO_TELEMETRY_DSQL_HOST` so TLS verification and IAM signing use that
   identity. The client resolves the regional record to private IPv4 on
   reconnect. [libpq host and hostaddr](https://www.postgresql.org/docs/current/libpq-connect.html)
3. From a managed administrative session with access through this endpoint and
   temporary `dsql:DbConnectAdmin` authorization for this cluster, open a
   verified `psql` connection as `admin` to `postgres`. A Systems Manager port
   forwarding session can use the serving host as a TCP bridge without
   assigning the admin role to that host. Use the private DSQL DNS name as
   `PGHOST` for TLS verification even when `PGHOSTADDR` points at a local
   tunnel. Generate a short-lived admin token for the private hostname.
   Provide it to the client with a protected mechanism and keep it out of
   command arguments, logs and shell history. Run the one-time migration with
   autocommit enabled using
   `psql -X -v ON_ERROR_STOP=1 -v writer_role_arn="$API_ROLE_ARN" -f infra/telemetry/schema.sql`.
   If a statement fails after earlier statements commit, inspect the installed
   schema and resume at that statement while ingress stays disabled.
   [DSQL tokens](https://docs.aws.amazon.com/aurora-dsql/latest/userguide/SECTION_authentication-token.html) ·
   [IAM database roles](https://docs.aws.amazon.com/aurora-dsql/latest/userguide/using-database-and-iam-roles.html)
4. Deploy the reviewed application through the protected release workflow.
   In a root-owned systemd drop-in for `tokyo-regional-api.service`, set
   `Environment=TOKYO_TELEMETRY_DSQL_HOST=<private-hostname>` and the optional
   `TOKYO_TELEMETRY_DSQL_ADDRESS` from step 2. Reload the unit
   configuration and restart the service. The collector stays disabled without
   this setting. With ingress still disabled, verify authenticated private
   POST handling with synthetic cells and confirm that independently counted
   route cells reach DSQL. Verify the API writer role cannot read the tables.
5. Verify ALB access and connection logs and WAF request logging and sampling
   remain disabled. Enable the exact POST listener route with the stack
   parameter. Verify authenticated POST, unauthenticated rejection, and existing
   route and raster behavior. Retention prunes rows in bounded transactions
   while the background writer is enabled, including with no traffic.

Set `EnableIngress=false` to pause collection at the ALB while the writer
continues its retention work. Keep the database and its retention runner until
the remaining data expires when retiring collection. The stack retains the
deletion-protected cluster on removal or rollback. Record any retained empty
cluster after an unsuccessful initial stack launch and review it for cleanup
before retrying. Cluster removal is a separate administrative operation.
