# Private nested CFD workers

The private compute EC2 prepares a bounded subset of the normal 1,024 m CFD
cores, including their PLATEAU roofs and interpolated JMA MSM wind. It uploads
one content-addressed request per nonempty patch through the existing S3
gateway endpoint. S3 sends the object event to SQS. A Python 3.12 x86-64 Lambda
runs the same NumPy pressure solver as EC2 and writes a checksummed result.
EC2 merges the returned 8 m patches in original plan order and applies the
existing blending and 1 m delivery encoding. The Lambda role has access only
to its queue, logs, and the job and result prefixes. The EC2 instance owns the
slot and archive publication.

The request includes the source revision, 176 × 176 little-endian roof grid,
patch origin, 30-minute slot, solver steps, and three forcing components. The
result carries the input digest, signed vertical velocity at 10 m and
continuity diagnostics. A conditional write handles duplicate SQS
deliveries. The coordinator verifies checksum, identity, shape and continuity
before use. If a transport or verification failure leaves a patch missing,
EC2 computes the patch locally. An explicit solver continuity failure
retains the existing regional background underneath that patch. S3 expires
jobs and results after two days. Failed deliveries go to a dead-letter queue.

## Capacity and rollout

The template defaults to four CFD workers and a disabled consumer. Enable
the consumer through `set-worker.sh`. It reads the unreserved regional quota
and the configured maximum concurrency of every lighting encoder mapping,
then requires at least 62 slots to remain for regular Lambda workloads after
both batch stages reach their caps. With 110 unreserved slots and a 48-worker
lighting encoder, establish at least 114 unreserved slots for four CFD
workers. Adjusting the two batch caps requires coordinating both stacks.
Recheck the calculation whenever either cap or quota changes. [Lambda SQS
scaling](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-scaling.html)

1. Build the reviewed worker with `bash infra/cfd-lambda/build.sh /tmp/cfd-lambda.zip`.
   The build uses NumPy from the uv lock and checks wheel hashes. Stage the ZIP
   in a private artifact bucket in Tokyo under its SHA-256 key.
2. Deploy `aws.yaml` with the artifact bucket and key, the compute role and
   gateway endpoint, and a dedicated spool bucket. Leave `EnableWorker=false`.
   Use `allow-compute-s3.sh <vpce-id> <spool-bucket> <compute-role-arn>` to add
   exact spool permissions to the current gateway policy. Check the policy
   diff and verify the Lambda artifact digest.
3. With the required combined capacity available, run
   `bash infra/cfd-lambda/set-worker.sh <stack-name> true`. Wait for the
   mapping to become enabled. Run a validation-only solve from the EC2
   runtime directory with the reviewed release. Use coordinates in the
   1 m raster's row and column order.

   ```sh
   release=/opt/tokyo-ec2-backend/current
   uv run --no-sync --project "$release" python "$release/scripts/ec2_cfd_archive.py" \
     --weather inputs/jma-msm.npz --time "$slot" --workers 8 \
     --around 168960 179200 1024 --offload-bucket "$spool" --offload-patches 1 \
     --output validation/cfd-lambda-tokyo-center.npz
   ```

4. Compare the validation file to the same command with the same weather
   and slot on EC2. Check the `CFD Lambda` completed and fallback counts,
   queue age and dead-letter metrics. Once verified, set
   `TOKYO_CFD_OFFLOAD_BUCKET` and optionally `TOKYO_CFD_OFFLOAD_PATCHES` in the
   compute service configuration. The default budget is 16 candidate
   patches per slot, with a maximum of 64. The rest of the patches run
   concurrently on EC2. Revert to EC2 by removing the bucket setting and
   disabling the consumer through `set-worker.sh <stack-name> false`.

Update the Lambda artifact and EC2 release together when the solver code
changes. The request binds to the solver revision and mismatches fall back
to EC2. Compare cloud p95 solve times and complete slot duration before
increasing the offload budget.

## Local runtime measurement

The packaged handler was run in the pinned AWS Lambda Python 3.12 image with
one CPU, 2 GiB, no network, and fake S3. A real PLATEAU core surrounding Tokyo
Station (139.75828–139.76961°E, 35.68138–35.69058°N) used archived JMA MSM
forcing for 2026-11-28 13:00 JST. The 200.9 m maximum roof required 34 layers.
The handler took 6.465 s and had 184.77 MiB peak RSS. All 20,736 signed
vertical-velocity and mask cells matched the EC2 code path bit for bit.
Air values ranged from −131 to +148 mm/s. The pressure residual fell from
0.01660 to 0.000001022 s⁻¹ RMS. The measurement covers one patch without
AWS network, SQS polling or cold-start latency.
