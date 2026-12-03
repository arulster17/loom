# Alarms on the scheduled RunPod reaper (docs/runpod-v2-migration-spec.md D15). Both notify
# this stack's own topic on ALARM and OK, so the bench stack stays standalone (one more
# confirmation mail to ops_email). Two alarms that do not overlap, since a failed run is
# still an invocation: (a) the reaper runs and fails, (b) the reaper does not run.
#
# The topic is not encrypted, like loom-platform-alerts: the AWS-managed alias/aws/sns key
# blocks CloudWatch alarm delivery, and a customer-managed key (about $1 a month) is not
# worth it for a topic that carries alarm names only.

resource "aws_sns_topic" "alerts" {
  name = "${var.name_prefix}-alerts"
}

resource "aws_sns_topic_subscription" "ops_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.ops_email
}

# (a) Two failed runs within three 15-minute periods. One failed run is one error (a
# timeout counts; maximum_retry_attempts = 0 in runpod_reaper.tf), so a single transient
# failure does not mail. Three periods, not two: rate(15 minutes) is not aligned to
# CloudWatch's clock-aligned periods, so jitter can leave one period empty (not breaching),
# which with 2 of 2 would delay the alarm or mail a false OK.
resource "aws_cloudwatch_metric_alarm" "runpod_reaper_errors" {
  alarm_name          = "${var.name_prefix}-runpod-reaper-errors"
  alarm_description   = "The RunPod reaper failed in two of the last three 15-minute periods"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.runpod_reaper.function_name }
  statistic           = "Sum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = 900
  evaluation_periods  = 3
  datapoints_to_alarm = 2
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

# (b) No invocation in four consecutive 15-minute periods: mails 60-75 minutes after the
# last run (plus the metric delay) when the schedule is disabled, its target or invoke
# permission is removed, or the function is deleted or throttled. No datapoint means no
# run, so missing data breaches. Quarter-hour periods rather than one 3600 s period: an
# hour period is clock-aligned, so a reaper that stops just after the hour would mail up
# to about two hours later. Runs about 15 minutes apart cannot leave four quarter-hours in
# a row empty, so schedule jitter cannot trip it.
resource "aws_cloudwatch_metric_alarm" "runpod_reaper_not_running" {
  alarm_name          = "${var.name_prefix}-runpod-reaper-not-running"
  alarm_description   = "The RunPod reaper has not run for four consecutive 15-minute periods"
  namespace           = "AWS/Lambda"
  metric_name         = "Invocations"
  dimensions          = { FunctionName = aws_lambda_function.runpod_reaper.function_name }
  statistic           = "Sum"
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  period              = 900
  evaluation_periods  = 4
  datapoints_to_alarm = 4
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
