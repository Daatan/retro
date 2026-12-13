# DNS for the Oracul.
#
# Until Daatan/platform#76 this file also held the EC2 box's Elastic IP and its association.
# The box, its EIP and its daily snapshots are gone from this stack: the Oracul runs on the GCE
# VM `oracul` since 2026-12-05 (Daatan/platform#72).

# The daatan.com zone is owned by platform/foundation — consumed here, never redefined.
data "aws_route53_zone" "daatan" {
  name         = "daatan.com."
  private_zone = false
}

# Both records predate this stack and are imported, not created. TTL was lowered
# from 300 to 60 ahead of the cutover so the one-time address change drained
# quickly; 60 is kept because it also bounds any future re-point.
#
# Since the step-3 cutover (Daatan/platform#72) both names point at the GCE VM
# `oracul`: its static address `oracul-ip`, reserved in Daatan/platform's gcp
# module. Daatan/platform's Cloud DNS copy of the zone (gcp/dns.tf) must carry the same
# value.
locals {
  oracul_gce_ip = "34.107.45.59"
}

resource "aws_route53_record" "oracle" {
  zone_id = data.aws_route53_zone.daatan.zone_id
  name    = "oracle.daatan.com"
  type    = "A"
  ttl     = 60
  records = [local.oracul_gce_ip]
}

resource "aws_route53_record" "bayes" {
  zone_id = data.aws_route53_zone.daatan.zone_id
  name    = "bayes.daatan.com"
  type    = "A"
  ttl     = 60
  records = [local.oracul_gce_ip]
}
