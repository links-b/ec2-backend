# Walking landmark ranking

The EC2 regional API searches the existing OSM place index for public-facing
landmarks near the requested walking distance. It checks a shortlist against
the directed walking graph and ranks reachable candidates with Amazon Bedrock
Converse. Only ordinal IDs, public names and categories, and rounded distance
errors enter the prompt. Origin and destination coordinates, client
identifiers, and route geometries stay on the API host. Bedrock can order the
validated IDs. Any other output triggers the local distance-based ranking.

## Activation

1. Verify that AWS Organizations permits `bedrock:InvokeModel` on the
   `us.anthropic.claude-sonnet-4-5-20250929-v1:0` profile from `us-east-1`.
   On the Workshop Studio account, Converse succeeded from `us-east-1`, while
   the equivalent Japan profile was denied by the organization policy. The
   US profile routes public landmark fields to Virginia, Ohio, or Oregon.
   AWS lists April 8, 2027 as the model's end-of-life date.
   [Claude Sonnet 4.5 model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-4-5.html)
2. Deploy [aws.yaml](aws.yaml) in Tokyo with the existing serving host's VPC,
   private subnet, security group, and role. It uses cross-region PrivateLink
   to the US East Bedrock Runtime. The deploy role needs
   `vpce:AllowMultiRegion`, and the VPC needs DNS support and DNS hostnames.
   Before activating ranking, confirm that
   `bedrock-runtime.us-east-1.amazonaws.com` resolves to the endpoint's
   private IP on the API host and that Converse succeeds under its instance role.
   [Cross-region AWS PrivateLink](https://docs.aws.amazon.com/vpc/latest/privatelink/aws-services-cross-region-privatelink-support.html)
3. Deploy the application through the protected-main workflow. Set
   `Environment=TOKYO_WALK_BEDROCK_ENABLED=1` in the root-owned drop-in for
   `tokyo-regional-api.service`. Reload systemd and restart the service.
4. Call the existing authenticated walking exploration route with a one-way
   example around Tokyo Station. Verify multiple candidates and
   `destination_selection: "bedrock"`. Check that a loop and the original
   two-point endpoint still work.

For rollback, remove the environment setting and restart the API. The
validated shortlist then uses deterministic distance-based ordering. A walk
without eligible named landmarks uses the existing network exploration.
The [API contract](../../docs/api.md#get-v1routeswalkingexplore) describes
the selection markers.
