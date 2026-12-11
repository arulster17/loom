# A5 (docs/phase1-m3-spec.md §13, §5.2 secrets): every secret of §5.2 (and M4's three,
# docs/phase1-m4-spec.md §2 P6, P7, P9; platform_m4_prereqs) exists, none has an
# aws_secretsmanager_secret_version in Terraform, each resource policy names only its
# reader role (the instance role; for serving-runpod-key, the serving reaper's role).
#
# Addresses this file expects (the spec names none):
#   aws_secretsmanager_secret.platform         for_each, one per secret, keyed by the name
#                                               after "loom/platform/" (e.g. "stripe")
#   aws_secretsmanager_secret_policy.platform  for_each with the same keys
#   aws_iam_role.instance                      the instance role
#   aws_iam_role.serving_reaper                the serving reaper's Lambda role
# A policy may refer to its role by ARN, or by the ARN built from the role's name.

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

# Distinct role ARNs (the mock gives every role the same one).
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

run "every_secret_of_5_2_exists" {
  command = plan

  # Exactly these: a new secret is also a new trivy finding (AWS-0098) that needs the
  # user's review in .github/terraform/trivy-findings.json (gate audit 2.18).
  assert {
    condition = toset(keys(aws_secretsmanager_secret.platform)) == toset([
      "stripe", "auth", "internal-token", "app-db-password", "redis", "pod-ca",
      "poolmgr-client", "pod-ca-next", "ses-smtp", "grafana", "serving-runpod-key",
      "poolmgr-runpod-key", "poolmgr-ssh", "poolmgr-lease-writer",
    ])
    error_message = "The keys of aws_secretsmanager_secret.platform are not exactly the 14 expected: ${jsonencode(sort(keys(aws_secretsmanager_secret.platform)))}."
  }

  assert {
    condition     = alltrue([for k, s in aws_secretsmanager_secret.platform : s.name == "loom/platform/${k}"])
    error_message = "Each secret is named loom/platform/<key>; got ${jsonencode({ for k, s in aws_secretsmanager_secret.platform : k => s.name })}."
  }

  assert {
    condition     = toset(keys(aws_secretsmanager_secret_policy.platform)) == toset(keys(aws_secretsmanager_secret.platform))
    error_message = "Every secret has a resource policy (aws_secretsmanager_secret_policy.platform, same keys)."
  }

  assert {
    condition     = alltrue([for k, p in aws_secretsmanager_secret_policy.platform : p.secret_arn == aws_secretsmanager_secret.platform[k].arn])
    error_message = "Each policy is attached to the secret with the same key."
  }
}

run "each_policy_names_only_its_reader_role" {
  command = plan

  assert {
    condition = alltrue([
      for k, p in aws_secretsmanager_secret_policy.platform :
      toset(regexall("arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+", p.policy)) == (
        k == "serving-runpod-key"
        ? toset([aws_iam_role.serving_reaper.arn])
        : toset([aws_iam_role.instance.arn])
        ) || toset(regexall("arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+", p.policy)) == (
        k == "serving-runpod-key"
        ? toset(["arn:aws:iam::123456789012:role/${aws_iam_role.serving_reaper.name}"])
        : toset(["arn:aws:iam::123456789012:role/${aws_iam_role.instance.name}"])
      )
    ])
    error_message = "Each secret policy names exactly one role: the instance role, or for serving-runpod-key only the serving reaper's role. Roles named: ${jsonencode({ for k, p in aws_secretsmanager_secret_policy.platform : k => regexall("arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+", p.policy) })}."
  }

  assert {
    condition = alltrue([
      for p in values(aws_secretsmanager_secret_policy.platform) :
      contains(flatten([for s in jsondecode(p.policy).Statement : flatten([s.Action])]), "secretsmanager:GetSecretValue")
    ])
    error_message = "Each secret policy governs secretsmanager:GetSecretValue."
  }
}

# M4-1 (docs/m4-1-ca-rollover-spec.md, "Terraform"): `pod-ca-next` holds the CA(s) trusted
# beside pod-ca's during a rollover, and loom-deploy reads it on the box. Its resource
# policy names the instance role; the instance policy allows secretsmanager:GetSecretValue
# on a resource that is its ARN or a `*` pattern matching it, with no condition; no Deny
# of the instance policy covers it. The secrets get ARNs of their own here (the mock gives
# every secret the same one, which would put pod-ca-next under the serving key's Deny).
run "pod_ca_next_is_read_by_the_instance_role" {
  command = plan

  override_resource {
    target          = aws_secretsmanager_secret.platform["pod-ca-next"]
    override_during = plan
    values = {
      id  = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/pod-ca-next-AbCdEf"
      arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/pod-ca-next-AbCdEf"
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

  assert {
    condition     = contains(keys(aws_secretsmanager_secret.platform), "pod-ca-next")
    error_message = "No pod-ca-next secret (aws_secretsmanager_secret.platform[\"pod-ca-next\"], loom/platform/pod-ca-next); keys: ${jsonencode(keys(aws_secretsmanager_secret.platform))}."
  }

  assert {
    condition = toset(regexall(
      "arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+",
      try(aws_secretsmanager_secret_policy.platform["pod-ca-next"].policy, "")
    )) == toset([aws_iam_role.instance.arn])
    error_message = "pod-ca-next's resource policy names the instance role and no other; got ${try(aws_secretsmanager_secret_policy.platform["pod-ca-next"].policy, "no policy")}."
  }

  assert {
    condition = anytrue(flatten([
      for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
        for a in flatten([s.Action]) : [
          for r in flatten([s.Resource]) :
          s.Effect == "Allow"
          && contains(["secretsmanager:GetSecretValue", "secretsmanager:*"], a)
          && length(try(s.Condition, {})) == 0
          && (
            r == "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/pod-ca-next-AbCdEf"
            || (endswith(r, "*") && startswith("arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/pod-ca-next-AbCdEf", trimsuffix(r, "*")))
          )
        ]
      ]
    ]))
    error_message = "The instance policy allows secretsmanager:GetSecretValue on pod-ca-next (its ARN or a matching * pattern, no condition); got ${aws_iam_role_policy.instance.policy}."
  }

  assert {
    condition = !anytrue(flatten([
      for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
        for a in flatten([s.Action]) : [
          for r in flatten([s.Resource]) :
          s.Effect == "Deny"
          && contains(["secretsmanager:GetSecretValue", "secretsmanager:*", "*"], a)
          && (
            r == "arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/pod-ca-next-AbCdEf"
            || (endswith(r, "*") && startswith("arn:aws:secretsmanager:us-east-1:123456789012:secret:loom/platform/pod-ca-next-AbCdEf", trimsuffix(r, "*")))
          )
        ]
      ]
    ]))
    error_message = "No Deny of the instance policy covers pod-ca-next; got ${aws_iam_role_policy.instance.policy}."
  }
}

run "source_has_no_secret_values" {
  command = plan

  module {
    source = "./tests/fixtures/source_scan"
  }

  assert {
    condition     = !contains(output.resource_types, "aws_secretsmanager_secret_version")
    error_message = "No aws_secretsmanager_secret_version: secret values never enter Terraform state (§5.2)."
  }
}

# B4 (docs/phase1-m3-acceptance.md): no platform secret readable by the user's principal,
# the RDS-managed master secret included. Its resource policy (secrets.tf,
# aws_secretsmanager_secret_policy.rds_master) is attached to the RDS instance's
# master_user_secret[0].secret_arn, names the instance role and no other principal, denies
# secretsmanager:GetSecretValue to Principal * under exactly one condition (aws:PrincipalArn
# not the instance role), allows it to the instance role, and governs no other action: RDS
# manages and rotates the secret through its service-linked role with DescribeSecret,
# PutSecretValue, RotateSecret, UpdateSecret, UpdateSecretVersionStage and the like, never
# GetSecretValue, so a policy that touches only GetSecretValue cannot lock RDS out.
run "rds_master_secret_is_read_by_the_instance_role_only" {
  command = plan

  assert {
    condition     = aws_secretsmanager_secret_policy.rds_master.secret_arn == aws_db_instance.platform.master_user_secret[0].secret_arn
    error_message = "The master secret's policy is attached to aws_db_instance.platform.master_user_secret[0].secret_arn; got ${aws_secretsmanager_secret_policy.rds_master.secret_arn}."
  }

  assert {
    condition     = aws_secretsmanager_secret_policy.rds_master.secret_arn == "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-mock-AbCdEf"
    error_message = "Test setup: the master secret's ARN comes from the mock (tests/mocks/aws, aws_db_instance)."
  }

  assert {
    condition = toset(regexall(
      "arn:aws:iam::[0-9]{12}:(?:role|user|root)[A-Za-z0-9+=,.@_/-]*",
      aws_secretsmanager_secret_policy.rds_master.policy
    )) == toset([aws_iam_role.instance.arn])
    error_message = "The master secret's policy names the instance role and no other principal; got ${aws_secretsmanager_secret_policy.rds_master.policy}."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_secretsmanager_secret_policy.rds_master.policy).Statement :
      s.Effect == "Deny"
      && toset(flatten([s.Action])) == toset(["secretsmanager:GetSecretValue"])
      && try(toset(flatten([s.Principal.AWS])) == toset(["*"]), s.Principal == "*", false)
      && try(toset(flatten([s.Resource])) == toset(["*"]), false)
      && try(toset(keys(s.Condition)) == toset(["ArnNotEquals"]), false)
      && try(toset(keys(s.Condition.ArnNotEquals)) == toset(["aws:PrincipalArn"]), false)
      && try(toset(flatten([s.Condition.ArnNotEquals["aws:PrincipalArn"]])) == toset([aws_iam_role.instance.arn]), false)
    ])
    error_message = "The master secret's policy has a Deny of secretsmanager:GetSecretValue to Principal * on * whose only condition is ArnNotEquals aws:PrincipalArn = the instance role; got ${aws_secretsmanager_secret_policy.rds_master.policy}."
  }

  assert {
    condition = anytrue([
      for s in jsondecode(aws_secretsmanager_secret_policy.rds_master.policy).Statement :
      s.Effect == "Allow"
      && contains(flatten([s.Action]), "secretsmanager:GetSecretValue")
      && try(toset(flatten([s.Principal.AWS])) == toset([aws_iam_role.instance.arn]), false)
      && length(try(s.Condition, {})) == 0
    ])
    error_message = "The master secret's policy allows secretsmanager:GetSecretValue to the instance role, with no condition; got ${aws_secretsmanager_secret_policy.rds_master.policy}."
  }

  # Every statement governs GetSecretValue only: no Deny or Allow of another action, and no
  # NotAction or NotPrincipal (a Deny with either would reach RDS's own calls).
  assert {
    condition = alltrue([
      for s in jsondecode(aws_secretsmanager_secret_policy.rds_master.policy).Statement :
      toset(flatten([try(s.Action, [])])) == toset(["secretsmanager:GetSecretValue"])
      && try(s.NotAction, null) == null
      && try(s.NotPrincipal, null) == null
    ])
    error_message = "Each statement of the master secret's policy governs secretsmanager:GetSecretValue only (no other action, no NotAction, no NotPrincipal), so RDS's management and rotation are untouched; got ${aws_secretsmanager_secret_policy.rds_master.policy}."
  }

  # The instance role still reads it: its policy allows GetSecretValue on the master
  # secret's ARN (iam.tf ReadTheRdsMasterSecret).
  assert {
    condition = anytrue(flatten([
      for s in jsondecode(aws_iam_role_policy.instance.policy).Statement : [
        for a in flatten([s.Action]) : [
          for r in flatten([s.Resource]) :
          s.Effect == "Allow" && a == "secretsmanager:GetSecretValue" && r == aws_db_instance.platform.master_user_secret[0].secret_arn
        ]
      ]
    ]))
    error_message = "The instance policy allows secretsmanager:GetSecretValue on the master secret; got ${aws_iam_role_policy.instance.policy}."
  }
}
