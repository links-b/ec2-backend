# Walking landmark ranking relay

The EC2 regional API checks public OSM landmarks against the directed walking
graph. It sends only ordinal IDs, public names and categories, and rounded
distance errors to a Tokyo Lambda through a Lambda interface VPC endpoint.
The relay checks those fields and invokes Claude Sonnet 4.5 using the fixed
`us.anthropic.claude-sonnet-4-5-20250929-v1:0` profile. Lambda uses its managed
network and signed HTTPS to call the US Bedrock Runtime. The US profile can run
in Virginia, Ohio, or Oregon. Origin and destination coordinates, client
identifiers, and route geometry stay on the API host. [Bedrock model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-4-5.html)

The endpoint allows only the serving instance role to invoke the relay. The
serving role grant requires this VPC endpoint. There is no Lambda function URL or
public application listener. The relay role can invoke only the selected
inference profile and its model destinations. The regional API still uses local
ranking whenever the relay cannot rank the shortlist. [Lambda PrivateLink](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc-endpoints.html)

## Release and activation

1. Zip `handler.py` at the root of the archive (`zip -X -j relay.zip handler.py`).
   Upload to the private Tokyo deployment artifact bucket at
   `bedrock-landmarks/<sha256-of-zip>.zip` with `If-None-Match: *`.
2. Deploy [aws.yaml](aws.yaml) in Tokyo with the serving host's VPC, private
   subnet, security group, and role, plus the bucket and archive key. Use
   `CAPABILITY_IAM`. Use the existing production relay stack for updates.
3. On the serving EC2, confirm that `lambda.ap-northeast-1.amazonaws.com`
   resolves to the endpoint's private IP. Use the instance role to invoke the
   output `RelayFunctionArn` with two synthetic public landmark records and
   verify that the response returns both ordinal IDs.
4. Deploy the backend from protected main. For an existing graph without the
   embedded spatial index, build the read-only cache from the deployed release.
   Pass the active `pedestrian-data` path and cache directory to
   `scripts/ec2_landmark_index.py`. Build the cache again if replacing it with
   another legacy graph. Newly built datasets include the index.
   Set `TOKYO_WALK_LANDMARK_INDEX_DIR=<cache-directory>`,
   `TOKYO_WALK_BEDROCK_ENABLED=1`, and
   `TOKYO_WALK_BEDROCK_RELAY_ARN=<RelayFunctionArn>` in a root-owned systemd
   drop-in for `tokyo-regional-api.service`. Reload systemd and restart the API.
5. Call the authenticated walking exploration endpoint near Tokyo Station and
   verify multiple candidates and `destination_selection: "bedrock"`. Check
   the loop and two-point routes too.

For rollback, remove the systemd drop-in and restart the API. The verified
shortlist then uses local distance-based ordering. With no eligible named
landmarks, the API uses network exploration. See the [API contract](../../docs/api.md#get-v1routeswalkingexplore).
