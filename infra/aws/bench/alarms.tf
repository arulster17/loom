# Alarms on the scheduled RunPod reaper (docs/runpod-v2-migration-spec.md D8, D15). All
# notify this stack's own topic on ALARM and OK, so the bench stack stays standalone (one
# more confirmation mail to ops_email). (a) the reaper runs and fails, (b) the reaper does
# not run (a failed run is still an invocation), (c) the reaper found a Loom-named queued
# pod, which (a) alone would miss when it happens once.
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

# (c) A Loom-named queued pod, one occurrence (D8). Loom never queues, so the reaper
# cancels such an entry and raises. On a live reaper that is one failed run: the next run
# sees the entry CANCELLED and succeeds, so (a)'s 2 of 3 never fires. The filter counts the
# reaper's log events holding "Loom never queues": its per-entry warning and the error the
# run raises (the Lambda runtime logs it), never the per-run summary line, so a clean run
# publishes nothing. No default value: periods without a match are missing, not breaching.
resource "aws_cloudwatch_log_metric_filter" "runpod_reaper_queued_pod" {
  name           = "${var.name_prefix}-runpod-reaper-queued-pod"
  log_group_name = aws_cloudwatch_log_group.runpod_reaper.name
  pattern        = "\"Loom never queues\""

  metric_transformation {
    namespace = "Loom/Bench"
    name      = "${var.name_prefix}-runpod-reaper-queued-pods"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "runpod_reaper_queued_pod" {
  alarm_name          = "${var.name_prefix}-runpod-reaper-queued-pod"
  alarm_description   = "The RunPod reaper found a Loom-named queued pod (Loom never queues)"
  namespace           = "Loom/Bench"
  metric_name         = "${var.name_prefix}-runpod-reaper-queued-pods"
  statistic           = "Sum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = 900
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]

  depends_on = [aws_cloudwatch_log_metric_filter.runpod_reaper_queued_pod]
}
