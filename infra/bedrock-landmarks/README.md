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
   `jp.amazon.nova-2-lite-v1:0` profile in Tokyo and on its model destinations
   in Tokyo and Osaka. Run a small Converse probe before rolling out. The
   profile keeps inference in Japan. [Nova 2 Lite model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-nova-2-lite.html)
2. Deploy [aws.yaml](aws.yaml) in Tokyo with the existing serving host's VPC,
   private subnet, security group, and role. The stack adds the interface
   endpoint and scoped runtime access. [Bedrock PrivateLink](https://docs.aws.amazon.com/bedrock/latest/userguide/vpc-interface-endpoints.html)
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
