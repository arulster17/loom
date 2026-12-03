"""Static checks on infra/aws/bench (terraform itself is not installed in CI)."""

import json
import logging
import re
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from loom_bench.providers import aws_ec2, aws_reaper, runpod_reaper_lambda
from loom_bench.providers.aws_ec2 import AwsSettings

TF_DIR = Path(__file__).resolve().parents[3] / "infra" / "aws" / "bench"
# The root module and its local modules (modules/host_network), not provider caches.
TF_FILES = sorted(p for p in TF_DIR.rglob("*.tf") if ".terraform" not in p.parts)


def tf_text() -> str:
    return "\n".join(p.read_text() for p in TF_FILES)


def test_terraform_files_present() -> None:
    names = {p.name for p in TF_FILES}
    assert {"versions.tf", "variables.tf", "main.tf", "reaper.tf", "outputs.tf"} <= names
    assert "runpod_reaper.tf" in names
    assert "alarms.tf" in names


@pytest.mark.parametrize("path", TF_FILES, ids=lambda p: p.name)
def test_braces_balance(path: Path) -> None:
    text = re.sub(r'"(?:[^"\\]|\\.)*"', '""', path.read_text())
    assert text.count("{") == text.count("}")
    assert text.count("[") == text.count("]")
    assert text.count("(") == text.count(")")


def test_no_account_ids_or_secrets() -> None:
    text = tf_text()
    assert not re.search(r"\b\d{12}\b", text)
    assert not re.search(r"hf_[A-Za-z0-9]{20,}", text)


def test_aws_settings_yaml_output_matches_settings_fields() -> None:
    outputs = (TF_DIR / "outputs.tf").read_text()
    m = re.search(r"aws_settings_yaml.*?yamlencode\(\{(.*?)\}\)", outputs, re.DOTALL)
    assert m
    keys = set(re.findall(r"^\s*(\w+)\s*=", m.group(1), re.MULTILINE))
    assert keys <= set(AwsSettings.model_fields)
    required = {n for n, f in AwsSettings.model_fields.items() if f.is_required()}
    assert required <= keys


def test_reaper_lambda_points_at_the_module() -> None:
    reaper_tf = (TF_DIR / "reaper.tf").read_text()
    src = re.search(r'source_file\s*=\s*"\$\{path\.module\}/([^"]+)"', reaper_tf)
    assert src
    assert (TF_DIR / src.group(1)).resolve() == Path(aws_reaper.__file__).resolve()
    assert 'handler          = "aws_reaper.lambda_handler"' in reaper_tf
    assert 'schedule_expression = "rate(15 minutes)"' in reaper_tf


def test_tag_conditions_match_provider_tags() -> None:
    text = tf_text()
    for tag in (aws_ec2.MANAGED_TAG, aws_ec2.TTL_TAG, aws_ec2.EXPERIMENT_TAG, aws_ec2.OWNER_TAG):
        assert f"aws:RequestTag/{tag}" in text
    assert f"ec2:ResourceTag/{aws_reaper.MANAGED_TAG}" in text
    assert "parameter/aws/service/deeplearning/*" in text
    assert aws_ec2.DLAMI_PARAMETER.startswith("/aws/service/deeplearning/")


def test_security_group_has_no_ingress() -> None:
    text = tf_text()
    assert not re.search(r"^\s*ingress\s*\{", text, re.MULTILINE)
    assert "ingress_rule" not in text
    assert "aws_security_group_rule" not in text


def test_every_extra_host_region_gets_a_network_the_reaper_and_the_runner_policy() -> None:
    regions_tf = (TF_DIR / "regions.tf").read_text()
    variables = (TF_DIR / "variables.tf").read_text()
    block = re.search(r'variable "extra_host_regions" \{(.*?)\n\}', variables, re.DOTALL)
    assert block
    supported = re.findall(r'"(us-[a-z]+-\d)"', block.group(1).split("validation")[0])
    assert supported == ["us-east-2", "us-west-2"]
    for region in supported:
        alias = region.replace("-", "_")
        assert f'alias  = "{alias}"' in regions_tf and f'region = "{region}"' in regions_tf
        module = re.search(rf'module "host_network_{alias}" \{{(.*?)\n\}}', regions_tf, re.DOTALL)
        assert module, region
        assert f'contains(var.extra_host_regions, "{region}")' in module.group(1)
        assert f"aws = aws.{alias}" in module.group(1)
    assert "host_regions  = concat([var.region], var.extra_host_regions)" in regions_tf
    # The one reaper Lambda reaps every host region: its env and its role's ARNs.
    reaper_tf = (TF_DIR / "reaper.tf").read_text()
    assert 'LOOM_REAPER_REGIONS = join(",", local.host_regions)' in reaper_tf
    assert "LOOM_REAPER_REGIONS" in Path(aws_reaper.__file__).read_text()
    assert "local.ec2_arn" not in reaper_tf  # every ARN there is per host region
    runner = (TF_DIR / "runner_policy.tf").read_text()
    assert "local.ec2_arn" not in runner and "${var.region}" not in runner
    assert "local.host_security_group_arns" in runner


def test_settings_yaml_lists_the_extra_regions_as_settings_read_them() -> None:
    outputs = (TF_DIR / "outputs.tf").read_text()
    pattern = r"extra_regions\s*=\s*\[for m in local.extra_host_networks : \{(.*?)\}\]"
    m = re.search(pattern, outputs)
    assert m
    keys = set(re.findall(r"(\w+)\s*=", m.group(1)))
    assert keys == {"region", "security_group_id", "subnet_ids"}
    assert keys <= set(aws_ec2.AwsRegion.model_fields)


def test_runpod_reaper_lambda_points_at_its_module() -> None:
    tf = (TF_DIR / "runpod_reaper.tf").read_text()
    src = re.search(r'source_file\s*=\s*"\$\{path\.module\}/([^"]+)"', tf)
    assert src
    assert (TF_DIR / src.group(1)).resolve() == Path(runpod_reaper_lambda.__file__).resolve()
    assert 'handler          = "runpod_reaper_lambda.lambda_handler"' in tf
    assert 'schedule_expression = "rate(15 minutes)"' in tf
    for var in (
        "LOOM_RUNPOD_KEY_SECRET_ID",
        "LOOM_RUNPOD_REAPER_PREFIX",
        "LOOM_RUNPOD_REAPER_DRY_RUN",
        "LOOM_RUNPOD_REAPER_MAX_PER_RUN",
    ):
        assert var in tf and var in Path(runpod_reaper_lambda.__file__).read_text()


def test_runpod_reaper_secret_has_no_value_and_only_its_role_reads_it() -> None:
    text = tf_text()
    assert "aws_secretsmanager_secret_version" not in text
    assert "secret_string" not in text
    tf = (TF_DIR / "runpod_reaper.tf").read_text()
    # The role's own policy: its log group and GetSecretValue on that one secret.
    policy = re.search(r'data "aws_iam_policy_document" "runpod_reaper" \{(.*?)\n\}', tf, re.DOTALL)
    assert policy
    actions = re.findall(r'"([a-z0-9]+:[A-Za-z]+)"', policy.group(1))
    assert sorted(actions) == [
        "logs:CreateLogStream",
        "logs:PutLogEvents",
        "secretsmanager:GetSecretValue",
    ]
    assert "aws_secretsmanager_secret.runpod_reaper_key.arn" in policy.group(1)
    assert "ec2:" not in policy.group(1)
    # The secret's resource policy denies everyone else.
    assert '"ArnNotEquals"' in tf and "aws_iam_role.runpod_reaper.arn" in tf
    # The EC2 reaper's role cannot read it.
    assert "secretsmanager" not in (TF_DIR / "reaper.tf").read_text()


def test_runpod_reaper_starts_in_dry_run() -> None:
    variables = (TF_DIR / "variables.tf").read_text()
    block = re.search(r'variable "runpod_reaper_dry_run" \{(.*?)\n\}', variables, re.DOTALL)
    assert block and "default     = true" in block.group(1)


# ---- Alarms on the RunPod reaper (docs/runpod-v2-migration-spec.md D15, section 6.3) ----


def tf_block(text: str, header: str) -> str:
    """The body of one top-level block, e.g. tf_block(text, 'resource "aws_sns_topic" "alerts"')."""
    m = re.search(rf"^{re.escape(header)} \{{\n(.*?)\n\}}", text, re.DOTALL | re.MULTILINE)
    assert m, f"{header} not found"
    return m.group(1)


def tf_attrs(body: str) -> dict[str, str]:
    """A block's own one-line attributes (two-space indent), values as raw HCL."""
    return {k: v.strip() for k, v in re.findall(r"^  (\w+)\s*=\s*(.+)$", body, re.MULTILINE)}


def alarm_block(name: str) -> str:
    alarms = (TF_DIR / "alarms.tf").read_text()
    return tf_block(alarms, f'resource "aws_cloudwatch_metric_alarm" "{name}"')


TOPIC = "[aws_sns_topic.alerts.arn]"
QUEUED_NAMESPACE = '"Loom/Bench"'
QUEUED_METRIC = '"${var.name_prefix}-runpod-reaper-queued-pods"'
REAPER_DIMENSION = "{ FunctionName = aws_lambda_function.runpod_reaper.function_name }"

ALARMS = {
    # (a) the reaper runs and fails: 2 failed runs within 3 quarter-hours.
    "runpod_reaper_errors": {
        "alarm_name": '"${var.name_prefix}-runpod-reaper-errors"',
        "namespace": '"AWS/Lambda"',
        "metric_name": '"Errors"',
        "dimensions": REAPER_DIMENSION,
        "statistic": '"Sum"',
        "comparison_operator": '"GreaterThanOrEqualToThreshold"',
        "threshold": "1",
        "period": "900",
        "evaluation_periods": "3",
        "datapoints_to_alarm": "2",
        "treat_missing_data": '"notBreaching"',
        "alarm_actions": TOPIC,
        "ok_actions": TOPIC,
    },
    # (b) the reaper does not run: 4 empty quarter-hours in a row (no datapoint breaches).
    "runpod_reaper_not_running": {
        "alarm_name": '"${var.name_prefix}-runpod-reaper-not-running"',
        "namespace": '"AWS/Lambda"',
        "metric_name": '"Invocations"',
        "dimensions": REAPER_DIMENSION,
        "statistic": '"Sum"',
        "comparison_operator": '"LessThanThreshold"',
        "threshold": "1",
        "period": "900",
        "evaluation_periods": "4",
        "datapoints_to_alarm": "4",
        "treat_missing_data": '"breaching"',
        "alarm_actions": TOPIC,
        "ok_actions": TOPIC,
    },
    # (c) a Loom-named queued pod was found (D8): one occurrence mails. A live reaper
    # cancels the entry and raises once; the next run sees it CANCELLED and succeeds, so
    # (a)'s 2-of-3 never sees a second error. The log metric filter below feeds it.
    "runpod_reaper_queued_pod": {
        "alarm_name": '"${var.name_prefix}-runpod-reaper-queued-pod"',
        "namespace": QUEUED_NAMESPACE,
        "metric_name": QUEUED_METRIC,
        "dimensions": None,  # the filter publishes the metric without dimensions
        "statistic": '"Sum"',
        "comparison_operator": '"GreaterThanOrEqualToThreshold"',
        "threshold": "1",
        "period": "900",
        "evaluation_periods": "1",
        "datapoints_to_alarm": "1",
        "treat_missing_data": '"notBreaching"',
        "alarm_actions": TOPIC,
        "ok_actions": TOPIC,
    },
}


@pytest.mark.parametrize("name", sorted(ALARMS))
def test_runpod_reaper_alarm_settings(name: str) -> None:
    body = alarm_block(name)
    attrs = tf_attrs(body)
    for key, want in ALARMS[name].items():
        assert attrs.get(key) == want, (name, key)
    assert attrs.get("alarm_description", "").startswith('"'), name
    # Never switched off, and no metric math in place of the plain metric pinned above.
    assert "actions_enabled" not in attrs, name
    assert "metric_query" not in body, name


def test_bench_stack_has_exactly_the_three_reaper_alarms_on_one_topic() -> None:
    text = tf_text()
    alarms = re.findall(r'^resource "aws_cloudwatch_metric_alarm" "(\w+)"', text, re.MULTILINE)
    assert sorted(alarms) == sorted(ALARMS)
    topics = re.findall(r'^resource "aws_sns_topic" "(\w+)"', text, re.MULTILINE)
    assert topics == ["alerts"]
    # The alarms watch different metrics: (a) the function runs and fails, (b) it does not
    # run (a failed run is still an invocation), (c) it found a Loom-named queued pod.
    metrics = {ALARMS[n]["metric_name"] for n in ALARMS}
    assert metrics == {'"Errors"', '"Invocations"', QUEUED_METRIC}


# ---- (c) Loom-named queued pod: a log metric filter on the reaper's log group (D8) ----


def queued_filter() -> dict[str, str]:
    alarms = (TF_DIR / "alarms.tf").read_text()
    body = tf_block(
        alarms, 'resource "aws_cloudwatch_log_metric_filter" "runpod_reaper_queued_pod"'
    )
    attrs = tf_attrs(body)
    transform = re.search(
        r"^  metric_transformation \{\n(.*?)\n  \}", body, re.DOTALL | re.MULTILINE
    )
    assert transform, "metric_transformation block"
    for key, value in re.findall(r"^    (\w+)\s*=\s*(.+)$", transform.group(1), re.MULTILINE):
        attrs[f"metric_transformation.{key}"] = value.strip()
    return attrs


def filter_phrase() -> str:
    """The filter's pattern is one quoted term: CloudWatch matches it as a case-sensitive
    substring of each log event."""
    m = re.fullmatch(r'"\\"([A-Za-z ]+)\\""', queued_filter()["pattern"])
    assert m, "pattern must be a single quoted phrase"
    return m.group(1)


def test_queued_pod_filter_feeds_the_queued_pod_alarm() -> None:
    attrs = queued_filter()
    assert attrs["name"] == '"${var.name_prefix}-runpod-reaper-queued-pod"'
    assert attrs["log_group_name"] == "aws_cloudwatch_log_group.runpod_reaper.name"
    assert attrs["metric_transformation.namespace"] == QUEUED_NAMESPACE
    assert attrs["metric_transformation.name"] == QUEUED_METRIC
    assert attrs["metric_transformation.value"] == '"1"'
    # No default value: a run without a match publishes nothing (notBreaching), not zeros.
    assert "metric_transformation.default_value" not in attrs
    filters = re.findall(
        r'^resource "aws_cloudwatch_log_metric_filter" "(\w+)"', tf_text(), re.MULTILINE
    )
    assert filters == ["runpod_reaper_queued_pod"]


QUEUED_NAME = "loom-bench-abcd1234-1765000000-a1b2c3"


def _empty_page(key: str, items: list[Mapping[str, str]]) -> bytes:
    return json.dumps(
        {key: items, "pagination": {"hasNextPage": False, "nextCursor": None}}
    ).encode()


def _reaper_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: str
) -> tuple[list[str], list[str]]:
    """One live handler run against an account whose only Loom resource is a queued entry
    with `status`; returns the reaper's log lines and the handler's error (Lambda logs it)."""
    monkeypatch.setenv("LOOM_RUNPOD_KEY_SECRET_ID", "secret")
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_PREFIX", "loom-bench")
    monkeypatch.setenv("LOOM_RUNPOD_REAPER_DRY_RUN", "false")
    monkeypatch.delenv("LOOM_RUNPOD_REAPER_SERVING", raising=False)
    entry = {"id": "queued000001", "name": QUEUED_NAME, "status": status}
    cancels: list[str] = []

    def send(method: str, url: str, headers: Mapping[str, str], timeout_s: float):
        path = urlsplit(url).path
        if method == "DELETE" and path == "/v2/queued-pods/queued000001":
            cancels.append(path)
            return 204, b""
        assert method == "GET", (method, url)
        listings = {
            "/v2/pods": ("pods", []),
            "/v2/network-volumes": ("networkVolumes", []),
            "/v2/queued-pods": ("queuedPods", [entry]),
        }
        return 200, _empty_page(*listings[path])

    caplog.clear()
    errors: list[str] = []
    with caplog.at_level(logging.INFO):
        try:
            runpod_reaper_lambda.lambda_handler(
                {}, None, transport=send, read_key=lambda _secret: "rpa_fake"
            )
        except RuntimeError as e:
            errors.append(f"[ERROR] RuntimeError: {e}")
    assert cancels == ([] if status != "QUEUED" else ["/v2/queued-pods/queued000001"])
    return [r.getMessage() for r in caplog.records], errors


def test_a_one_off_queued_pod_mails_once_though_the_errors_alarm_needs_two_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # D8's promise on a live reaper: the run that cancels the entry raises once, and the
    # next run sees it CANCELLED and succeeds. One error is below (a)'s 2 of 3, so (c)
    # must catch the occurrence from the logs, and must not match a clean run.
    assert int(time.time()) > 1765000000  # the queued entry's TTL is in the past
    phrase = filter_phrase()
    first_logs, first_errors = _reaper_run(monkeypatch, caplog, "QUEUED")
    assert first_errors, "the run that finds a Loom-named queued pod raises"
    assert any(phrase in line for line in first_logs)
    assert all(phrase in e for e in first_errors)
    next_logs, next_errors = _reaper_run(monkeypatch, caplog, "CANCELLED")
    assert next_errors == []
    assert next_logs, "the clean run still logs its summary"
    assert not any(phrase in line for line in next_logs)
    errors_alarm = ALARMS["runpod_reaper_errors"]
    assert int(errors_alarm["datapoints_to_alarm"]) > len(first_errors) + len(next_errors)
    queued_alarm = ALARMS["runpod_reaper_queued_pod"]
    assert queued_alarm["datapoints_to_alarm"] == queued_alarm["evaluation_periods"] == "1"


def test_errors_alarm_counts_one_error_per_failed_run() -> None:
    # D15: with no async retries a failed (or timed-out) scheduled run is exactly one
    # Errors datapoint, and the quarter-hour periods match the schedule.
    tf = (TF_DIR / "runpod_reaper.tf").read_text()
    invoke = tf_attrs(
        tf_block(tf, 'resource "aws_lambda_function_event_invoke_config" "runpod_reaper"')
    )
    assert invoke["maximum_retry_attempts"] == "0"
    rule = tf_attrs(tf_block(tf, 'resource "aws_cloudwatch_event_rule" "runpod_reaper"'))
    assert rule["schedule_expression"] == '"rate(15 minutes)"'
    assert "is_enabled" not in rule and "state" not in rule
    for name in ALARMS:
        assert ALARMS[name]["period"] == str(15 * 60)


def test_alerts_topic_mails_ops_email() -> None:
    alarms = (TF_DIR / "alarms.tf").read_text()
    topic = tf_attrs(tf_block(alarms, 'resource "aws_sns_topic" "alerts"'))
    assert topic["name"] == '"${var.name_prefix}-alerts"'
    subs = re.findall(r'^resource "aws_sns_topic_subscription" "(\w+)"', tf_text(), re.MULTILINE)
    assert subs == ["ops_email"]
    sub = tf_attrs(tf_block(alarms, 'resource "aws_sns_topic_subscription" "ops_email"'))
    assert sub == {
        "topic_arn": "aws_sns_topic.alerts.arn",
        "protocol": '"email"',
        "endpoint": "var.ops_email",
    }
    outputs = (TF_DIR / "outputs.tf").read_text()
    assert (
        tf_attrs(tf_block(outputs, 'output "alerts_topic_arn"'))["value"]
        == "aws_sns_topic.alerts.arn"
    )


def test_ops_email_is_required_and_validated_like_the_platform() -> None:
    body = tf_block((TF_DIR / "variables.tf").read_text(), 'variable "ops_email"')
    attrs = tf_attrs(body)
    assert "default" not in attrs
    assert attrs["type"] == "string"
    platform_vars = (TF_DIR.parent / "platform" / "variables.tf").read_text()
    platform = tf_block(platform_vars, 'variable "ops_email"')
    want = re.search(r"condition\s*=\s*(.+)", platform)
    got = re.search(r"condition\s*=\s*(.+)", body)
    assert want and got and got.group(1).strip() == want.group(1).strip()
    # No address is committed anywhere in the stack (it lives in the gitignored tfvars).
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", tf_text())
