# A35, Terraform half (docs/phase1-m3-spec.md §13, §6.11, §6.12, §5.2 site/iam, §5.6): the
# variables `domain`, `brand_name` and `releases_bucket` have no defaults; they fill the
# SSM parameter /loom/platform/site (String), whose JSON has exactly the 7 keys of §6.12:
# domain, brand_name, ops_email, releases_bucket (from the variables, the bucket name may
# come from the bucket), db_host, db_port (a JSON number) and db_master_secret_arn (from
# the RDS instance's address, port and master_user_secret[0].secret_arn), plus M4's
# elastic_ip and lease_bucket (docs/phase1-m4-spec.md §2 P10; platform_m4_prereqs); only the
# instance role may read it. The ops_email key is var.site_email when set, else
# var.ops_email; alarm and budget mail always go to var.ops_email. (The scan for domain
# literals and loom-deploy's rendering are pytest, another area.)
#
# Addresses this file expects (the spec names none):
#   aws_ssm_parameter.site                         the site parameter (value or insecure_value)
#   aws_db_instance.platform                       the RDS instance (see platform_rds)
#   aws_s3_bucket.releases                         the releases bucket (see platform_releases_bucket)
#   aws_iam_role_policy.instance                   the instance role's inline policy
#   aws_iam_role_policy.serving_reaper, aws_iam_role_policy.github_images,
#   aws_iam_user_policy.ses_smtp,
#   aws_iam_user_policy.poolmgr_lease_writer       the stack's other identities' policies
# A run cannot omit a variable that has no default (terraform test stops with "No value
# for required variable" before any assertion), so "no default" is read from
# variables.tf through the source scan.
#
# The RDS instance and the releases bucket get distinct mocked values here, so the
# expected JSON is built from them: the address, port and secret come from the instance,
# whatever the configuration sets.

mock_provider "aws" {
  source          = "./tests/mocks/aws"
  override_during = plan
}

mock_provider "aws" {
  alias           = "us_east_1"
  source          = "./tests/mocks/aws_us_east_1"
  override_during = plan
}

variables {
  domain          = "example.test"
  brand_name      = "Example Brand"
  ops_email       = "ops@example.test"
  budget_usd      = 108
  releases_bucket = "loom-test-releases"
}

override_resource {
  target          = aws_db_instance.platform
  override_during = plan
  values = {
    address  = "loom-site-db.csite.us-east-1.rds.amazonaws.com"
    endpoint = "loom-site-db.csite.us-east-1.rds.amazonaws.com:6543"
    port     = 6543
    master_user_secret = [{
      kms_key_id    = "arn:aws:kms:us-east-1:123456789012:key/mock-site"
      secret_arn    = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-site-XyZaBc"
      secret_status = "active"
    }]
  }
}

override_resource {
  target          = aws_s3_bucket.releases
  override_during = plan
  values = {
    id  = "loom-test-releases"
    arn = "arn:aws:s3:::loom-test-releases"
  }
}

run "domain_brand_name_and_releases_bucket_have_no_defaults" {
  command = plan

  module {
    source = "./tests/fixtures/source_scan"
  }

  assert {
    condition     = output.variable_declared["domain"] == 1 && output.variable_declared["brand_name"] == 1
    error_message = "variables.tf declares variable \"domain\" and variable \"brand_name\" once each; found ${jsonencode(output.variable_declared)}."
  }

  assert {
    condition     = !output.variable_has_default["domain"] && !output.variable_has_default["brand_name"]
    error_message = "domain and brand_name must have no default (terraform plan asks for them, §6.11); defaults found: ${jsonencode(output.variable_has_default)}."
  }

  assert {
    condition     = output.variable_declared["releases_bucket"] == 1 && !output.variable_has_default["releases_bucket"]
    error_message = "variables.tf declares variable \"releases_bucket\" once, with no default (S3 names are global, §5.6); found ${jsonencode(output.variable_declared)}, defaults ${jsonencode(output.variable_has_default)}."
  }
}

run "site_parameter_holds_the_keys_of_6_12" {
  command = plan

  assert {
    condition     = aws_ssm_parameter.site.name == "/loom/platform/site" && aws_ssm_parameter.site.type == "String"
    error_message = "The site parameter is /loom/platform/site, type String."
  }

  assert {
    condition     = coalesce(aws_ssm_parameter.site.tier, "Standard") == "Standard"
    error_message = "The site parameter is Standard tier (free)."
  }

  assert {
    condition = jsonencode(jsondecode(
      aws_ssm_parameter.site.insecure_value == null || aws_ssm_parameter.site.insecure_value == ""
      ? nonsensitive(aws_ssm_parameter.site.value)
      : aws_ssm_parameter.site.insecure_value
      )) == jsonencode({
      brand_name           = "Example Brand"
      db_host              = aws_db_instance.platform.address
      db_master_secret_arn = aws_db_instance.platform.master_user_secret[0].secret_arn
      db_port              = aws_db_instance.platform.port
      domain               = "example.test"
      elastic_ip           = aws_eip.platform.public_ip
      lease_bucket         = aws_s3_bucket.leases.bucket
      ops_email            = "ops@example.test"
      releases_bucket      = "loom-test-releases"
    })
    error_message = "The site parameter is exactly the JSON of §6.12: {\"domain\", \"brand_name\", \"ops_email\", \"releases_bucket\" (the variables), \"db_host\" (aws_db_instance.platform.address), \"db_port\" (its port, a JSON number), \"db_master_secret_arn\" (master_user_secret[0].secret_arn), and M4's \"elastic_ip\" (aws_eip.platform.public_ip) and \"lease_bucket\" (the lease bucket's name)}, nothing else. Got ${aws_ssm_parameter.site.insecure_value == null || aws_ssm_parameter.site.insecure_value == "" ? nonsensitive(aws_ssm_parameter.site.value) : aws_ssm_parameter.site.insecure_value}."
  }

  # The mocked instance's values, so the comparison above is not between two defaults.
  assert {
    condition = (
      aws_db_instance.platform.address == "loom-site-db.csite.us-east-1.rds.amazonaws.com"
      && aws_db_instance.platform.master_user_secret[0].secret_arn == "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-site-XyZaBc"
    )
    error_message = "Test setup: the RDS instance's address and master secret come from this file's override."
  }
}

run "site_parameter_follows_the_variables" {
  command = plan

  variables {
    domain          = "other-placeholder.test"
    brand_name      = "Other Name"
    ops_email       = "other-ops@other-placeholder.test"
    releases_bucket = "other-test-releases"
  }

  override_resource {
    target          = aws_s3_bucket.releases
    override_during = plan
    values = {
      id  = "other-test-releases"
      arn = "arn:aws:s3:::other-test-releases"
    }
  }

  assert {
    condition = jsonencode(jsondecode(
      aws_ssm_parameter.site.insecure_value == null || aws_ssm_parameter.site.insecure_value == ""
      ? nonsensitive(aws_ssm_parameter.site.value)
      : aws_ssm_parameter.site.insecure_value
      )) == jsonencode({
      brand_name           = "Other Name"
      db_host              = aws_db_instance.platform.address
      db_master_secret_arn = aws_db_instance.platform.master_user_secret[0].secret_arn
      db_port              = aws_db_instance.platform.port
      domain               = "other-placeholder.test"
      elastic_ip           = aws_eip.platform.public_ip
      lease_bucket         = aws_s3_bucket.leases.bucket
      ops_email            = "other-ops@other-placeholder.test"
      releases_bucket      = "other-test-releases"
    })
    error_message = "The site parameter changes with var.domain, var.brand_name, var.ops_email and var.releases_bucket."
  }
}

# site_email (user, 2026-12-03): the site parameter's ops_email key (Caddy's TLS contact
# and the acceptance run's admin sign-in, read by loom-deploy) is var.site_email when set,
# else var.ops_email; the alarm topic's subscription and the budget's subscribers always
# mail var.ops_email.

run "site_email_unset_site_parameter_gets_ops_email" {
  command = plan

  assert {
    condition = jsondecode(
      aws_ssm_parameter.site.insecure_value == null || aws_ssm_parameter.site.insecure_value == ""
      ? nonsensitive(aws_ssm_parameter.site.value)
      : aws_ssm_parameter.site.insecure_value
    ).ops_email == "ops@example.test"
    error_message = "With site_email unset (default null), the site parameter's ops_email is var.ops_email."
  }
}

run "site_email_set_splits_site_from_alarm_and_budget_mail" {
  command = plan

  variables {
    ops_email  = "alerts@example.test"
    site_email = "site-admin@example.test"
  }

  assert {
    condition = jsondecode(
      aws_ssm_parameter.site.insecure_value == null || aws_ssm_parameter.site.insecure_value == ""
      ? nonsensitive(aws_ssm_parameter.site.value)
      : aws_ssm_parameter.site.insecure_value
    ).ops_email == "site-admin@example.test"
    error_message = "With site_email set, the site parameter's ops_email key (TLS contact, acceptance admin) is var.site_email."
  }

  assert {
    condition     = aws_sns_topic_subscription.ops_email.endpoint == "alerts@example.test"
    error_message = "The alarm topic's subscription mails var.ops_email, not var.site_email; got ${aws_sns_topic_subscription.ops_email.endpoint}."
  }

  assert {
    condition = length(aws_budgets_budget.monthly.notification) == 4 && alltrue([
      for n in aws_budgets_budget.monthly.notification :
      toset(n.subscriber_email_addresses) == toset(["alerts@example.test"])
    ])
    error_message = "Every budget notification (4) mails var.ops_email only, not var.site_email; got ${jsonencode([for n in aws_budgets_budget.monthly.notification : n.subscriber_email_addresses])}."
  }
}

run "site_email_must_be_an_email_address" {
  command = plan

  variables {
    site_email = "not-an-email"
  }

  expect_failures = [
    var.site_email,
  ]
}

# An empty site_email is rejected too: coalesce() would otherwise skip it and fall back
# to ops_email without a word.
run "site_email_must_not_be_empty" {
  command = plan

  variables {
    site_email = ""
  }

  expect_failures = [
    var.site_email,
  ]
}

run "only_the_instance_role_reads_the_site_parameter" {
  command = plan

  assert {
    condition = anytrue(flatten([
      for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
        for a in flatten([s.Action]) : [
          for r in flatten([s.Resource]) :
          s.Effect == "Allow" && a == "ssm:GetParameter" && r == aws_ssm_parameter.site.arn
        ]
      ]
    ]))
    error_message = "The instance role may ssm:GetParameter on the site parameter."
  }

  # An Allow statement without Action (NotAction) fails here: s.Action does not exist.
  assert {
    condition = alltrue([
      for p in [
        aws_iam_role_policy.serving_reaper.policy,
        aws_iam_role_policy.github_images.policy,
        aws_iam_user_policy.ses_smtp.policy,
        aws_iam_user_policy.poolmgr_lease_writer.policy,
      ] :
      alltrue([
        for a in flatten([for s in jsondecode(p).Statement : flatten([s.Action]) if s.Effect == "Allow"]) :
        !startswith(lower(a), "ssm:") && !can(regex("^[^:]*[*?]", a))
      ])
    ])
    error_message = "No other role or user of the stack may read SSM parameters (serving reaper, OIDC role, SES SMTP user, lease writer): no ssm: action and no wildcard service prefix (*, *:*)."
  }
}
