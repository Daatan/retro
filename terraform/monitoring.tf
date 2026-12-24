# No CloudWatch alarm is left here. Both watched the extractor on Bedrock, which it left on
# 2026-12-03 (Daatan/platform#69), and both went with the AWS exit (Daatan/platform#76):
# `retro-extractor-invocations-zero` on 2026-12-20 and `retro-extractor-invocation-client-errors`
# on Mark's go of 2026-12-24. The GCP alert `oracul-extractor-vertex-invocations-zero`
# (Daatan/platform gcp/monitoring.tf) watches the extractor now.
