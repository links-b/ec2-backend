# Private EC2 lighting worker

The worker builds PLATEAU texture coordinates, traces sunlight and indirect illumination, and encodes ASTC and PNG texture variants on EC2. It publishes SQLite geometry and texture releases through the private S3 gateway endpoint. The serving instance installs finished data and keeps serving the previous complete release during a build.

The deployed Tokyo instance is \`c7i.24xlarge\` with 96 vCPU and an encrypted 200 GiB gp3 disk. The account currently has 256 Standard On-Demand vCPUs and zero G/VT vCPUs for both On-Demand and Spot. A full-detail Tokyo Station pilot on this instance traced 16 samples per texel with up to 20 diffuse bounces and used an observed Himawari cloud field. Preparation, tracing, texture encoding and upload took 26.12 seconds for that tile.

## Provisioning

Deploy [aws.yaml](aws.yaml) with the existing private subnet, its Amazon Linux 2023 x86-64 AMI, the S3 service prefix list, the Systems Manager endpoint security group, and the existing ingest and release buckets. The worker requires IMDSv2. Its security group allows connections to the two AWS endpoint destinations on TCP 443. Add the role to the shared S3 endpoint policy for the exact object scopes in the template. Apply [configure-bucket.sh](configure-bucket.sh) to the ingest bucket. The script preserves the existing policy and lifecycle rules, restricts publishing to the bake role and endpoint, and expires lighting release payloads after seven days.

Stage the canonical inputs at \`incoming/bootstrap/\` and the pinned KTX-Software and xatlas archives at \`incoming/lighting-inputs/tools/\`. [bootstrap-worker.sh](bootstrap-worker.sh) verifies the binary and source archive SHA-256 pins before extraction. Use the SHA-256 of the submitted bootstrap script as an independent pin in the operator SSM request. [stage-code.sh](stage-code.sh) uploads source files and prints their manifest SHA-256. [configure-worker.sh](configure-worker.sh) takes the bucket name, source manifest SHA-256, bootstrap SHA-256 and installer SHA-256. Run it through the Systems Manager command on this worker.

The worker picks up the promoted production GitHub release from the fixed install helper. It takes a shared lease on that release for a running bake. The verified one-time source bundle is available before the first promoted release.

## Daily operation

Install the services with [install-service.sh](install-service.sh), specifying the ingest bucket. Set \`EnableDailyWake=true\` in CloudFormation and enable \`tokyo-lighting-bake.timer\` after confirming those units are healthy. EventBridge starts this exact instance at 13:03 JST. The systemd timer attempts the daily 13:00 JST slot from 13:10 through 20:40 JST. It freezes the first valid Himawari observation for retry and uses the matching JMA model cloud field when satellite timing falls outside the accepted window. Settings such as thread count and sample count are in \`/etc/tokyo-lighting/worker.conf\`.

Create the root-owned \`/etc/tokyo-lighting/stop-after-bake\` flag to stop the instance after successful publication. A failure leaves the instance available for the remaining retries and inspection. To inspect a failed or ongoing batch, use Systems Manager and run \`journalctl -u tokyo-lighting-bake\` and \`systemctl list-timers tokyo-lighting-bake.timer\`.

Regional weather retains its separate 30-minute schedule. The API lighting catalog describes available completed bake slots and their coverage. [EventBridge universal targets](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-universal.html)
