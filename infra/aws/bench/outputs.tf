output "region" {
  value = var.region
}

output "bucket" {
  value = aws_s3_bucket.bench.bucket
}

output "instance_profile_name" {
  value = aws_iam_instance_profile.instance.name
}

output "instance_role_arn" {
  value = aws_iam_role.instance.arn
}

output "security_group_id" {
  value = aws_security_group.instance.id
}

output "subnet_ids" {
  value = sort(data.aws_subnets.default.ids)
}

output "hf_token_secret_name" {
  value = var.hf_token_secret_name
}

output "reaper_function_name" {
  value = aws_lambda_function.reaper.function_name
}

output "runpod_reaper_function_name" {
  value = aws_lambda_function.runpod_reaper.function_name
}

output "runpod_reaper_secret_name" {
  description = "Put the RunPod API key here (plain string): docs/aws-setup.md, step 8."
  value       = aws_secretsmanager_secret.runpod_reaper_key.name
}

output "alerts_topic_arn" {
  description = "The SNS topic the RunPod reaper's alarms notify (confirm the email subscription)."
  value       = aws_sns_topic.alerts.arn
}

output "runner_policy_arn" {
  description = "Attach to the user or role that runs `bench run`."
  value       = aws_iam_policy.runner.arn
}

output "runner_policy_json" {
  value = data.aws_iam_policy_document.runner.json
}

output "aws_settings_yaml" {
  description = "AwsSettings for loom_bench: terraform output -raw aws_settings_yaml > aws.local.yaml"
  value = yamlencode({
    region                = var.region
    bucket                = aws_s3_bucket.bench.bucket
    instance_profile_name = aws_iam_instance_profile.instance.name
    security_group_id     = aws_security_group.instance.id
    subnet_ids            = sort(data.aws_subnets.default.ids)
    hf_token_secret_name  = var.hf_token_secret_name
    owner                 = var.owner
    name_prefix           = var.name_prefix
    extra_regions         = [for m in local.extra_host_networks : { region = m.region, security_group_id = m.security_group_id, subnet_ids = m.subnet_ids }]
  })
}

output "host_regions" {
  description = "Every region GPU hosts may launch in, the primary first; the reaper covers each."
  value       = local.host_regions
}

output "extra_host_networks" {
  description = "Security group and default-VPC subnets per extra host region (AwsSettings.extra_regions)."
  value       = local.extra_host_networks
}
