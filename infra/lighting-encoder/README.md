# Private lighting encoder

EC2 owns the numerical computation for lighting, radiation, and CFD, including
pressure projection. The bake EC2 computes linear light and writes a bounded,
checksummed Zstandard job per tile under `v1/jobs/` in a dedicated private S3 bucket. S3 sends a
notification to SQS. A single Lambda invocation encodes a tile's two surfaces
to ASTC KTX2 with mipmaps and Zstandard supercompression, plus PNG for image
clients. It writes one result object to `v1/results/`. Results carry content
identity, tile and atlas validation, texture dimensions and ETags. S3 expires
both prefixes after seven days.

The bake worker verifies that every tile result is available and checks the
content and texture headers before constructing the immutable SQLite slot.
A missing result times out the build and leaves the published pointer on
the previous release. A retry reuses completed results and re-notifies only
uncompleted jobs. SQS retries at least once and eventually moves failures to
the dead-letter queue. The Lambda has no access to the published data bucket.

## Production operation

The production SQS mapping is enabled at 48 concurrent invocations. The EC2
worker has passed the nonpublishing Tokyo Station canary and has the encoder
bucket configured. Monitor queue age, errors, throttles, and visible
dead-letter messages. A failed or incomplete batch leaves the current data
pointer in place. A manually activated encoder ZIP requires the same codec
revision as the promoted EC2 application.

## Provision and verify

1. Fetch the same pinned KTX-Software 4.4.2 Linux x86-64 archive as the bake
   bootstrap. Run `bash infra/lighting-encoder/build.sh <ktx.tar.bz2> <encoder.zip>`.
   The script checks the archive digest and installs the locked CPython 3.12
   wheels for x86-64. Upload the ZIP under a content-derived key in the
   operator-approved lighting artifact prefix in the private ingest bucket in Tokyo
   (`incoming/lighting-inputs/tools/lambda-encoder/` in the production account).
2. Apply `aws.yaml` with the artifact bucket and object key, a dedicated S3
   spool bucket name, the bake role, and the existing bake S3 gateway endpoint.
   Use `EnableWorker=false` for the initial deployment. Run
   `allow-bake-s3.sh <vpce-id> <spool-bucket> <bake-role-arn>` to add the three
   scoped permissions to the existing gateway policy. Verify the exact policy
   changes and absence of public access.
3. Enable consumption and run a nonpublishing single-tile bake with
   `--method prt --tile 53394611 --encoder-bucket <spool-bucket>`. Confirm that
   four textures are written and both ground encodings remain 1024 × 1024.
   Exercise a repeat before enabling production. The AWS allowance defaults to
   48 concurrent invocations, capped at the event source. With 110 unreserved
   slots in Tokyo at rollout, 62 remain available to other functions at peak
   encoder load. The encoder has no reserved concurrency. Check the shared
   regional quota, catalog throttling, and SQS age before raising the cap.
4. Set `TOKYO_LIGHTING_ENCODER_BUCKET` in the bake worker's existing systemd
   environment file. Validate the freshly published 672-tile release through
   the private pipeline and the existing authenticated API. Compare wall time
   for S3 job upload, SQS drain, result download and SQLite assembly with the
   previous local encode stage. Unset the variable to use the local encoder
   during a rollback.

Update the deployed ZIP in lockstep with the bake code. The job protocol checks
the codec source revision and rejects inputs meant for a different version.
Drain existing work before swapping the Lambda artifact. AWS endpoint changes
and verification require the operator session.
