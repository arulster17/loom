# Secret containers only: Terraform never holds a value (no aws_secretsmanager_secret_version),
# so values stay out of the state. Values come from `loom-deploy secrets init` and the
# user's runbook steps (docs/phase1-m3-spec.md §5.2, §6.3).

locals {
  # Key after loom/platform/ and the JSON keys the secret holds (for the description).
  platform_secrets = {
    "stripe"             = "secret_key, webhook_secret"
    "auth"               = "auth_secret, google_id, google_secret"
    "internal-token"     = "the internal token (plain string)"
    "app-db-password"    = "the loom_app role's database credential (plain string)"
    "redis"              = "the Redis credential, ca_crt, server_crt, server_key"
    "pod-ca"             = "crt, key"
    "poolmgr-client"     = "crt, key"
    "pod-ca-next"        = "crt: CA certificate(s) trusted beside pod-ca's during a rollover (empty otherwise)"
    "ses-smtp"           = "SMTP username and credential"
    "grafana"            = "the Grafana admin credential"
    "serving-runpod-key" = "the serving RunPod API key (empty until M4; only the serving reaper reads it)"

    # M4 (docs/phase1-m4-spec.md §2 P6, P7, P9). Read by the instance role, like the ones
    # above; the instance role is the reader of every secret except serving-runpod-key.
    "poolmgr-runpod-key"   = "the pool manager's RunPod API key for the serving account (plain string; the operator puts it, M4)"
    "poolmgr-ssh"          = "the pool manager's SSH private key for serving pods (made by secrets init, M4)"
    "poolmgr-lease-writer" = "access_key_id, secret_access_key of the IAM user loom-poolmgr-lease-writer (the operator creates the key, M4)"
  }
}

resource "aws_secretsmanager_secret" "platform" {
  for_each = local.platform_secrets

  name                    = "loom/platform/${each.key}"
  description             = "Loom platform: ${each.value}"
  recovery_window_in_days = 7
}

# Each secret may be read by its one reader role. The serving key's reader is the serving
# reaper, not the instance role (which also has an explicit Deny on it, iam.tf).
resource "aws_secretsmanager_secret_policy" "platform" {
  for_each = local.platform_secrets

  secret_arn = aws_secretsmanager_secret.platform[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Whatever other IAM policies in the account allow, only the reader role reads
        # (the pattern infra/aws/bench uses for the reaper key).
        Sid       = "OnlyTheReaderRoleReads"
        Effect    = "Deny"
        Principal = { AWS = "*" }
        Action    = ["secretsmanager:GetSecretValue"]
        Resource  = "*"
        Condition = {
          ArnNotEquals = {
            "aws:PrincipalArn" = each.key == "serving-runpod-key" ? aws_iam_role.serving_reaper.arn : aws_iam_role.instance.arn
          }
        }
      },
      {
        Sid    = "TheReaderRole"
        Effect = "Allow"
        Principal = {
          AWS = each.key == "serving-runpod-key" ? aws_iam_role.serving_reaper.arn : aws_iam_role.instance.arn
        }
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = "*"
      },
    ]
  })
}

# The RDS-managed secret of the master user loom_owner (rds.tf, manage_master_user_password)
# gets the same kind of policy: only the instance role reads it (loom-deploy's migrate on
# the box, iam.tf ReadTheRdsMasterSecret). RDS made the secret and keeps managing it: RDS
# works on it through its service-linked role AWSServiceRoleForRDS, whose AWS-managed policy
# (AmazonRDSServiceRolePolicy) grants it DescribeSecret, PutSecretValue, RotateSecret,
# UpdateSecret, UpdateSecretVersionStage, ListSecretVersionIds, DeleteSecret and
# TagResource on rds!* secrets, never GetSecretValue. So this policy, which denies only
# GetSecretValue, leaves RDS's rotation and management as they are (CloudTrail, 2026-12-02:
# the secret's first rotation was DescribeSecret, PutSecretValue and RotateSecret by that
# role). If RDS ever makes a new secret (management turned off and on, or a new instance),
# its ARN changes: the new secret has no policy until the next apply replaces this one.
resource "aws_secretsmanager_secret_policy" "rds_master" {
  secret_arn = aws_db_instance.platform.master_user_secret[0].secret_arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyTheReaderRoleReads"
        Effect    = "Deny"
        Principal = { AWS = "*" }
        Action    = ["secretsmanager:GetSecretValue"]
        Resource  = "*"
        Condition = {
          ArnNotEquals = {
            "aws:PrincipalArn" = aws_iam_role.instance.arn
          }
        }
      },
      {
        Sid       = "TheReaderRole"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.instance.arn }
        Action    = ["secretsmanager:GetSecretValue"]
        Resource  = "*"
      },
    ]
  })
}
