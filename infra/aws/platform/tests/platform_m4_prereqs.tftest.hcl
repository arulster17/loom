# M4's Terraform prerequisites (docs/phase1-m4-spec.md §2 P6, P7, P9, P10, P11; §9 Q2 (b)):
#   P6   loom/platform/poolmgr-runpod-key, read by the instance role only (unlike
#        serving-runpod-key, which the instance role is denied and the serving reaper reads)
#   P7   loom/platform/poolmgr-ssh, read by the instance role only
#   P9   the IAM user loom-poolmgr-lease-writer: s3:PutObject, GetObject, DeleteObject on
#        the lease bucket's serving/leases/* and s3:ListBucket on the lease bucket with
#        an s3:prefix condition on serving/leases/, nothing else; no access key in
#        Terraform (the operator makes it, as for loom-ses-smtp); its key's container
#        loom/platform/poolmgr-lease-writer, read by the instance role only
#   P10  the site parameter's keys elastic_ip (the EIP's address) and lease_bucket
#   P11  LOOM_RUNPOD_REAPER_DRY_RUN follows var.serving_reaper_dry_run (default true), and
#        the defaults keep the M3 state (dry run on, schedule and P1 actions off)
#
# Addresses this file expects:
#   aws_secretsmanager_secret.platform[...], aws_secretsmanager_secret_policy.platform[...]
#   aws_iam_role.instance, aws_iam_role_policy.instance
#   aws_iam_role.serving_reaper, aws_iam_role_policy.serving_reaper
#   aws_iam_user.poolmgr_lease_writer, aws_iam_user_policy.poolmgr_lease_writer
#   aws_s3_bucket.leases, aws_eip.platform, aws_ssm_parameter.site
#   aws_lambda_function.serving_reaper, aws_cloudwatch_event_rule.serving_reaper,
#   aws_cloudwatch_metric_alarm.p1a, .p1b
#
# The mock gives every role, every secret and every bucket the same ARN, so this file
# gives the ones it compares distinct values (a bucket's name is set by s3.tf, so only
# its id and ARN are overridden).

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
  target          = aws_iam_role.instance
  override_during = plan
  values = {
    arn = "arn:aws:iam::123456789012:role/mock-instance-role"
  }
}

override_resource {
  target          = aws_iam_role.serving_reaper
  override_during = plan
  values = {
    arn = "arn:aws:iam::123456789012:role/mock-serving-reaper-role"
  }
}

override_resource {
  target          = aws_iam_user.poolmgr_lease_writer
  override_during = plan
  values = {
    id  = "loom-poolmgr-lease-writer"
    arn = "arn:aws:iam::123456789012:user/loom-poolmgr-lease-writer"
  }
}

override_resource {
  target          = aws_s3_bucket.leases
  override_during = plan
  values = {
    id  = "loom-m4-leases"
    arn = "arn:aws:s3:::loom-m4-leases"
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

override_resource {
  target          = aws_eip.platform
  override_during = plan
  values = {
    public_ip = "198.51.100.23"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.platform["serving-runpod-key"]
  override_during = plan
  values = {
    id  = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/serving-runpod-key-AbCdEf"
    arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/serving-runpod-key-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.platform["poolmgr-runpod-key"]
  override_during = plan
  values = {
    id  = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/poolmgr-runpod-key-AbCdEf"
    arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/poolmgr-runpod-key-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.platform["poolmgr-ssh"]
  override_during = plan
  values = {
    id  = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/poolmgr-ssh-AbCdEf"
    arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/poolmgr-ssh-AbCdEf"
  }
}

override_resource {
  target          = aws_secretsmanager_secret.platform["poolmgr-lease-writer"]
  override_during = plan
  values = {
    id  = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/poolmgr-lease-writer-AbCdEf"
    arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/poolmgr-lease-writer-AbCdEf"
  }
}

# ---- P6, P7, P9: the secret containers and their one reader -------------------------

run "m4_secrets_are_read_by_the_instance_role_only" {
  command = plan

  assert {
    condition = alltrue([
      for k in ["poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer"] :
      try(aws_secretsmanager_secret.platform[k].name, "") == "loom/platform/${k}"
    ])
    error_message = "Missing M4 secret containers (aws_secretsmanager_secret.platform[\"poolmgr-runpod-key\" | \"poolmgr-ssh\" | \"poolmgr-lease-writer\"], named loom/platform/<key>); keys: ${jsonencode(keys(aws_secretsmanager_secret.platform))}."
  }

  # The resource policy names the instance role and no other role or user.
  assert {
    condition = alltrue([
      for k in ["poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer"] :
      toset(regexall("arn:aws:iam::[0-9]{12}:(?:role|user)/[A-Za-z0-9+=,.@_/-]+", try(aws_secretsmanager_secret_policy.platform[k].policy, "")))
      == toset(["arn:aws:iam::123456789012:role/mock-instance-role"])
    ])
    error_message = "Each M4 secret's resource policy names the instance role and no other principal; got ${jsonencode({ for k in ["poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer"] : k => try(aws_secretsmanager_secret_policy.platform[k].policy, "no policy") })}."
  }

  # The policy denies GetSecretValue to every principal but the instance role, and allows
  # it to the instance role.
  assert {
    condition = alltrue([
      for k in ["poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer"] :
      anytrue([
        for s in jsondecode(aws_secretsmanager_secret_policy.platform[k].policy).Statement :
        s.Effect == "Deny"
        && contains(flatten([s.Action]), "secretsmanager:GetSecretValue")
        && try(toset(flatten([s.Principal.AWS])) == toset(["*"]), s.Principal == "*", false)
        && try(toset(flatten([s.Condition.ArnNotEquals["aws:PrincipalArn"]])) == toset(["arn:aws:iam::123456789012:role/mock-instance-role"]), false)
      ])
      && anytrue([
        for s in jsondecode(aws_secretsmanager_secret_policy.platform[k].policy).Statement :
        s.Effect == "Allow"
        && contains(flatten([s.Action]), "secretsmanager:GetSecretValue")
        && try(toset(flatten([s.Principal.AWS])) == toset(["arn:aws:iam::123456789012:role/mock-instance-role"]), false)
      ])
    ])
    error_message = "Each M4 secret's policy has a Deny of secretsmanager:GetSecretValue to Principal * unless aws:PrincipalArn is the instance role, and an Allow of it to the instance role."
  }

  # The instance policy allows GetSecretValue on each (its ARN or a matching * pattern, no
  # condition), and no Deny of it covers them.
  assert {
    condition = alltrue([
      for arn in [
        aws_secretsmanager_secret.platform["poolmgr-runpod-key"].arn,
        aws_secretsmanager_secret.platform["poolmgr-ssh"].arn,
        aws_secretsmanager_secret.platform["poolmgr-lease-writer"].arn,
      ] :
      anytrue(flatten([
        for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
          for a in flatten([s.Action]) : [
            for r in flatten([s.Resource]) :
            s.Effect == "Allow"
            && a == "secretsmanager:GetSecretValue"
            && length(try(s.Condition, {})) == 0
            && (r == arn || (endswith(r, "*") && startswith(arn, trimsuffix(r, "*"))))
          ]
        ]
      ]))
      && !anytrue(flatten([
        for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
          for a in flatten([s.Action]) : [
            for r in flatten([s.Resource]) :
            s.Effect == "Deny"
            && contains(["secretsmanager:GetSecretValue", "secretsmanager:*", "*"], a)
            && (r == arn || (endswith(r, "*") && startswith(arn, trimsuffix(r, "*"))))
          ]
        ]
      ]))
    ])
    error_message = "The instance policy allows secretsmanager:GetSecretValue on the three M4 secrets and denies none of them; got ${aws_iam_role_policy.instance.policy}."
  }

  # Neither the serving reaper nor the lease writer has any secretsmanager grant on them.
  assert {
    condition = !anytrue(flatten([
      for p in [aws_iam_role_policy.serving_reaper.policy, aws_iam_user_policy.poolmgr_lease_writer.policy] : [
        for s in jsondecode(p).Statement : [
          for r in flatten([s.Resource]) :
          s.Effect == "Allow" && strcontains(r, "poolmgr-")
        ]
      ]
    ]))
    error_message = "Only the instance role is granted the M4 secrets: the serving reaper's role and the lease writer name none of them."
  }
}

# The contrast (P6): the manager's key is the instance role's; the reaper's key stays
# denied to it and read by the serving reaper only.
run "serving_runpod_key_stays_the_serving_reapers" {
  command = plan

  assert {
    condition = toset(regexall(
      "arn:aws:iam::[0-9]{12}:(?:role|user)/[A-Za-z0-9+=,.@_/-]+",
      aws_secretsmanager_secret_policy.platform["serving-runpod-key"].policy
    )) == toset(["arn:aws:iam::123456789012:role/mock-serving-reaper-role"])
    error_message = "serving-runpod-key's policy names the serving reaper's role only; got ${aws_secretsmanager_secret_policy.platform["serving-runpod-key"].policy}."
  }

  assert {
    condition = anytrue(flatten([
      for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
        for a in flatten([s.Action]) : [
          for r in flatten([s.Resource]) :
          s.Effect == "Deny" && contains(["secretsmanager:*", "secretsmanager:GetSecretValue"], a)
          && r == aws_secretsmanager_secret.platform["serving-runpod-key"].arn
        ]
      ]
    ]))
    error_message = "The instance policy still denies the serving-runpod-key secret (iam.tf, NeverTheServingRunpodKey)."
  }
}

# ---- P9: the lease writer ----------------------------------------------------------

run "lease_writer_may_only_touch_lease_records" {
  command = plan

  assert {
    condition     = aws_iam_user.poolmgr_lease_writer.name == "loom-poolmgr-lease-writer"
    error_message = "The lease writer is the IAM user loom-poolmgr-lease-writer."
  }

  # As loom-ses-smtp: the operator's key is outside Terraform, so destroy deletes it too.
  assert {
    condition     = aws_iam_user.poolmgr_lease_writer.force_destroy == true
    error_message = "loom-poolmgr-lease-writer has force_destroy = true (its access key is created outside Terraform)."
  }

  assert {
    condition     = contains([aws_iam_user.poolmgr_lease_writer.name, aws_iam_user.poolmgr_lease_writer.id], aws_iam_user_policy.poolmgr_lease_writer.user)
    error_message = "aws_iam_user_policy.poolmgr_lease_writer belongs to aws_iam_user.poolmgr_lease_writer."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_user_policy.poolmgr_lease_writer.policy).Statement :
      s.Effect == "Allow" && can(s.Action) && can(s.Resource)
      && !can(s.NotAction) && !can(s.NotResource) && !can(s.Principal) && !can(s.NotPrincipal)
    ])
    error_message = "The lease writer's statements are plain Allow statements with Action and Resource; got ${aws_iam_user_policy.poolmgr_lease_writer.policy}."
  }

  # Exactly these (action, resource) pairs, from the lease bucket (not the releases one).
  assert {
    condition = toset(flatten([
      for s in jsondecode(aws_iam_user_policy.poolmgr_lease_writer.policy).Statement : [
        for a in flatten([s.Action]) : [for r in flatten([s.Resource]) : "${a} ${r}"]
      ]
      ])) == toset([
      "s3:PutObject arn:aws:s3:::loom-m4-leases/serving/leases/*",
      "s3:GetObject arn:aws:s3:::loom-m4-leases/serving/leases/*",
      "s3:DeleteObject arn:aws:s3:::loom-m4-leases/serving/leases/*",
      "s3:ListBucket arn:aws:s3:::loom-m4-leases",
    ])
    error_message = "The lease writer may s3:PutObject, GetObject and DeleteObject on the lease bucket's serving/leases/* and s3:ListBucket on the lease bucket, nothing else; got ${aws_iam_user_policy.poolmgr_lease_writer.policy}."
  }

  # The object actions carry no condition; ListBucket carries exactly one: s3:prefix under
  # serving/leases/.
  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_user_policy.poolmgr_lease_writer.policy).Statement :
      contains(flatten([s.Action]), "s3:ListBucket") ? (
        toset(flatten([s.Action])) == toset(["s3:ListBucket"])
        && length(keys(try(s.Condition, {}))) == 1
        && contains(["StringLike", "StringEquals"], try(one(keys(s.Condition)), ""))
        && try(toset(keys(values(s.Condition)[0])) == toset(["s3:prefix"]), false)
        && length(try(flatten([values(s.Condition)[0]["s3:prefix"]]), [])) > 0
        && alltrue([for v in try(flatten([values(s.Condition)[0]["s3:prefix"]]), []) : startswith(v, "serving/leases/")])
      ) : length(try(s.Condition, {})) == 0
    ])
    error_message = "s3:ListBucket is in a statement of its own whose only condition is s3:prefix (StringLike or StringEquals) with values under serving/leases/; the object actions have no condition. Got ${aws_iam_user_policy.poolmgr_lease_writer.policy}."
  }
}

# ---- P10: the site keys -------------------------------------------------------------

run "site_parameter_has_elastic_ip_and_lease_bucket" {
  command = plan

  assert {
    condition     = jsondecode(aws_ssm_parameter.site.insecure_value).elastic_ip == "198.51.100.23"
    error_message = "The site parameter's elastic_ip is aws_eip.platform.public_ip; got ${aws_ssm_parameter.site.insecure_value}."
  }

  assert {
    condition = (
      jsondecode(aws_ssm_parameter.site.insecure_value).lease_bucket == aws_s3_bucket.leases.bucket
      && aws_s3_bucket.leases.bucket == "loom-platform-leases-123456789012"
    )
    error_message = "The site parameter's lease_bucket is the lease bucket's name (loom-platform-leases-<account>, s3.tf); got ${aws_ssm_parameter.site.insecure_value}."
  }

  assert {
    condition     = jsondecode(aws_ssm_parameter.site.insecure_value).releases_bucket == "loom-test-releases"
    error_message = "lease_bucket is the lease bucket, not the releases bucket; got ${aws_ssm_parameter.site.insecure_value}."
  }
}

# ---- P11: the serving reaper's dry run and schedule ----------------------------------

run "defaults_keep_the_m3_reaper_state" {
  command = plan

  assert {
    condition     = aws_lambda_function.serving_reaper.environment[0].variables["LOOM_RUNPOD_REAPER_DRY_RUN"] == "true"
    error_message = "With the defaults LOOM_RUNPOD_REAPER_DRY_RUN is \"true\" (as M3 left it)."
  }

  assert {
    condition = (
      aws_cloudwatch_event_rule.serving_reaper.state == "DISABLED"
      && aws_cloudwatch_metric_alarm.p1a.actions_enabled == false
      && aws_cloudwatch_metric_alarm.p1b.actions_enabled == false
    )
    error_message = "With the defaults the reaper's schedule is disabled and the P1 alarms' actions are off."
  }
}

run "m4_values_make_the_reaper_live" {
  command = plan

  variables {
    serving_reaper_enabled = true
    serving_reaper_dry_run = false
  }

  assert {
    condition     = aws_lambda_function.serving_reaper.environment[0].variables["LOOM_RUNPOD_REAPER_DRY_RUN"] == "false"
    error_message = "serving_reaper_dry_run = false sets LOOM_RUNPOD_REAPER_DRY_RUN=\"false\" (the only value the reaper reads as live, runpod_reaper_lambda.py:863)."
  }

  assert {
    condition = (
      aws_cloudwatch_event_rule.serving_reaper.state == "ENABLED"
      && aws_cloudwatch_metric_alarm.p1a.actions_enabled == true
      && aws_cloudwatch_metric_alarm.p1b.actions_enabled == true
    )
    error_message = "serving_reaper_enabled = true enables the schedule and the P1 alarms' actions."
  }

  assert {
    condition = (
      aws_lambda_function.serving_reaper.environment[0].variables["LOOM_RUNPOD_REAPER_SERVING"] == "true"
      && !contains(keys(aws_lambda_function.serving_reaper.environment[0].variables), "LOOM_RUNPOD_REAPER_PREFIX")
    )
    error_message = "The serving rule stays on and LOOM_RUNPOD_REAPER_PREFIX stays unset (the serving rule matches loom-serve- whatever the prefix)."
  }
}

# Each variable acts alone: dry run off with the schedule still disabled (an invoke by
# hand would act), and the schedule on with dry run still on.
run "dry_run_and_schedule_are_independent" {
  command = plan

  variables {
    serving_reaper_enabled = true
    serving_reaper_dry_run = true
  }

  assert {
    condition = (
      aws_lambda_function.serving_reaper.environment[0].variables["LOOM_RUNPOD_REAPER_DRY_RUN"] == "true"
      && aws_cloudwatch_event_rule.serving_reaper.state == "ENABLED"
    )
    error_message = "serving_reaper_enabled = true leaves dry run on while serving_reaper_dry_run is true."
  }
}

run "dry_run_off_alone" {
  command = plan

  variables {
    serving_reaper_dry_run = false
  }

  assert {
    condition = (
      aws_lambda_function.serving_reaper.environment[0].variables["LOOM_RUNPOD_REAPER_DRY_RUN"] == "false"
      && aws_cloudwatch_event_rule.serving_reaper.state == "DISABLED"
    )
    error_message = "serving_reaper_dry_run = false turns dry run off without enabling the schedule."
  }
}
