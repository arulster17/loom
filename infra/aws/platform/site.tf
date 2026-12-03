# The site parameter: the one place the domain and the product name are set, plus the keys
# loom-deploy reads (docs/phase1-m3-spec.md §6.11, §6.12). Standard tier, free. Nothing
# here is secret: the RDS master secret is named by its ARN only. Only the instance role
# may read it (iam.tf).

resource "aws_ssm_parameter" "site" {
  name = "/loom/platform/site"
  type = "String"
  tier = "Standard"

  # ops_email: site_email when set, else ops_email. The key keeps its name: loom-deploy
  # reads it as Caddy's TLS contact and the acceptance run's admin address (§6.12), so a
  # rename would change that contract for no gain.
  insecure_value = jsonencode({
    domain               = var.domain
    brand_name           = var.brand_name
    ops_email            = coalesce(var.site_email, var.ops_email)
    releases_bucket      = aws_s3_bucket.releases.bucket
    db_host              = aws_db_instance.platform.address
    db_port              = aws_db_instance.platform.port
    db_master_secret_arn = aws_db_instance.platform.master_user_secret[0].secret_arn

    # M4 (docs/phase1-m4-spec.md §2 P10): the box's address, rendered into the serving
    # file's gateway_egress_cidrs, and the lease bucket, LOOM_POOLMGR_LEASE_BUCKET.
    elastic_ip   = aws_eip.platform.public_ip
    lease_bucket = aws_s3_bucket.leases.bucket
  })
}
