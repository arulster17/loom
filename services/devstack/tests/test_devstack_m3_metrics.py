"""Metric names agree across the alarms, the CloudWatch agent and the services (M3 spec
§5.3, §6.9, A9).

For every Prometheus series an alarm of §5.3 reads:
- `infra/aws/platform/alarms.tf` has an alarm on it in namespace `Loom/Platform`;
- the CloudWatch agent's allowlist (`deploy/cloudwatch-agent.json`, its
  `metric_selectors`) lets it through, with exactly the dimension sets the alarms read;
- the owning service exports it, with the alarm's labels: each service's registry is
  scraped in-process (gateway `GatewayMetrics`, pool manager `PoolmgrMetrics`, billing's
  module registry), and every counter an alarm reads with fixed label values is
  initialised to 0 for each value at process start (here: once the service's modules are
  imported and its metrics object exists).

Counter math (§5.3) is the implementer's choice, pinned here only for consistency: either
every counter alarm sums deltas (`statistic`/`stat = "Sum"`, no metric math) or every one
uses `RATE()`/`DIFF()` metric math on cumulative values; if the agent config says which it
sends (a key or value naming `delta` or `cumulative`), the alarms agree with it.

H1 (§5.3, the platform heartbeat) has one alarm per scrape job that counts the datapoints
of an unlabelled gauge the job's service samples from the moment its endpoint answers, so a
period with none is a failed scrape. It cannot read Prometheus' `up`: the CloudWatch agent
drops untyped internal series and never sends it (live in Stage B, 2026-12-02), so nothing
here declares or reads `up`.

Conversely, every metric an alarm reads in `Loom/Platform` is one of §5.3's series or one
of the CloudWatch agent's host metrics (`disk_used_percent`, `mem_used_percent`: the
instance role may put metrics only in that namespace, §5.2 iam, so the agent's disk and
memory metrics of §6.9 live there too). An alarm on a §5.3 series names the series in its resource
block (`metric_name`, possibly inside `metric_query { metric { ... } }`); its namespace may
be a literal or a simple `local.<name>` / `var.<name>` (resolved from the directory's
`.tf` files).
"""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
ALARMS = ROOT / "infra" / "aws" / "platform" / "alarms.tf"
AGENT = ROOT / "deploy" / "cloudwatch-agent.json"

STRIPE_TYPES = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
    "charge.refunded",
    "charge.dispute.created",
)

# name -> (owner, kind, label names the service must export (the dimensions an alarm
# reads, or the labels whose values are initialised), label values initialised at start)
SERIES: dict[str, tuple[str, str, set[str], dict[str, tuple[str, ...]]]] = {
    "loom_poolmgr_creates_total": ("poolmgr", "counter", {"result"}, {}),
    "loom_poolmgr_pool_reason": ("poolmgr", "gauge", {"reason"}, {}),
    "loom_poolmgr_ca_expiry_seconds": ("poolmgr", "gauge", set(), {}),
    "loom_gateway_settle_spool_depth": ("gateway", "gauge", set(), {}),
    "loom_gateway_settle_failures_total": ("gateway", "counter", set(), {}),
    "loom_gateway_client_cert_expiry_seconds": ("gateway", "gauge", set(), {}),
    "loom_billing_stripe_unapplied_stale_total": (
        "billing",
        "counter",
        {"type"},
        {"type": STRIPE_TYPES},
    ),
    "loom_billing_stripe_unapplied_stale_events": ("billing", "gauge", set(), {}),
    "loom_billing_stripe_webhooks_total": (
        "billing",
        "counter",
        {"result"},
        {"result": ("signature_mismatch", "stale_timestamp")},
    ),
    "loom_billing_stripe_webhook_errors_total": (
        "billing",
        "counter",
        {"status"},
        {"status": ("503", "500")},
    ),
    "loom_billing_stripe_handler_failures_total": (
        "billing",
        "counter",
        {"path"},
        {"path": ("webhook", "retry", "pending_clawback")},
    ),
    "loom_billing_stripe_retry_last_success_seconds": ("billing", "gauge", set(), {}),
}
COUNTERS = sorted(n for n, (_, kind, _, _) in SERIES.items() if kind == "counter")
# Unlabelled gauges with no sample until their value exists (user decision 1.4,
# 2026-11-19): §5.3 initialises counters only, and G3 treats missing data as breaching, so
# the client-certificate expiry has no sample before a certificate loads. Its family is
# still described from process start (HELP and TYPE in the exposition, the registry names
# it); only the sample is not required on a bare `GatewayMetrics()`.
SAMPLED_ONCE_LOADED = {"loom_gateway_client_cert_expiry_seconds"}


# ---------------------------------------------------------------- alarms.tf


PLATFORM = ALARMS.parent
NAMESPACE = "Loom/Platform"
# The CloudWatch agent's own host metrics (§6.9 "plus disk and memory"): the instance
# role may put metrics only in Loom/Platform (§5.2 iam), so they live there too, and an
# alarm on the data volume's disk (§5.3) reads one of them.
HOST_METRICS = {"disk_used_percent", "mem_used_percent"}
EXPORTED = {*SERIES, *HOST_METRICS}


def strip_comments(text: str) -> str:
    """HCL without `#`, `//` and `/* */` comments; quoted strings are kept whole."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        elif c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def body_at(text: str, start: int) -> str:
    """The text from `start` (just after a `{`) to its matching `}`."""
    depth, i = 1, start
    while depth and i < len(text):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        i += 1
    return text[start : i - 1]


def labelled_blocks(text: str, header: str) -> dict[str, str]:
    return {
        m.group(1): body_at(text, m.end()) for m in re.finditer(header + r'\s+"([^"]+)"\s*\{', text)
    }


def alarm_blocks() -> dict[str, str]:
    assert ALARMS.is_file(), "infra/aws/platform/alarms.tf does not exist"
    text = strip_comments(ALARMS.read_text())
    blocks = labelled_blocks(text, r'\bresource\s+"aws_cloudwatch_metric_alarm"')
    assert blocks, "alarms.tf defines no aws_cloudwatch_metric_alarm"
    return blocks


def simple_values() -> dict[str, str]:
    """`local.<name>` and `var.<name>` -> their plain string value, from every `.tf` of
    infra/aws/platform (so a namespace written once as a local resolves)."""
    values: dict[str, str] = {}
    for tf in sorted(PLATFORM.glob("*.tf")):
        text = strip_comments(tf.read_text())
        for m in re.finditer(r"\blocals\s*\{", text):
            for a in re.finditer(r'^\s*(\w+)\s*=\s*"([^"$]*)"\s*$', body_at(text, m.end()), re.M):
                values.setdefault(f"local.{a.group(1)}", a.group(2))
        for name, body in labelled_blocks(text, r"\bvariable").items():
            d = re.search(r'^\s*default\s*=\s*"([^"$]*)"', body, re.M)
            if d:
                values.setdefault(f"var.{name}", d.group(1))
    return values


def namespaces(body: str, values: dict[str, str]) -> list[str | None]:
    """Each `namespace = ...` in an alarm block, resolved; None when it is not a literal or
    a simple local/variable."""
    found: list[str | None] = []
    for m in re.finditer(r'\bnamespace\s*=\s*(?:"([^"]*)"|([\w.]+))', body):
        found.append(m.group(1) if m.group(1) is not None else values.get(m.group(2)))
    return found


def reads(metric: str) -> re.Pattern[str]:
    return re.compile(rf'\bmetric_name\s*=\s*"{re.escape(metric)}"')


def alarms_reading(metric: str) -> dict[str, str]:
    pat = reads(metric)
    return {k: b for k, b in alarm_blocks().items() if pat.search(b)}


def split_blocks(text: str) -> tuple[str, list[str]]:
    """(`text` without its nested blocks, the nested blocks' bodies). A nested block is
    `name {` (such as `metric_query {` or `metric {`); a map such as `dimensions = { ... }`
    is an attribute and stays in the text."""
    flat, nested, i = [], [], 0
    for m in re.finditer(r"\b\w+\s*\{", text):
        if m.start() < i:
            continue
        body = body_at(text, m.end())
        flat.append(text[i : m.start()])
        nested.append(body)
        i = m.end() + len(body) + 1
    flat.append(text[i:])
    return "".join(flat), nested


def metric_scopes(text: str) -> list[str]:
    """Each block's own attributes: the alarm's and those of every nested block (so the
    `dimensions` of a `metric_query { metric { ... } }` sit beside its `metric_name`)."""
    flat, nested = split_blocks(text)
    return [flat, *(scope for body in nested for scope in metric_scopes(body))]


# One `key = value` of a `dimensions` map literal: the key a name or a quoted name, the
# value a quoted string or a plain reference (`var.x`, `aws_instance.platform.id`).
DIMENSION_PAIR = re.compile(
    r'\s*(?:"([A-Za-z_][\w-]*)"|([A-Za-z_][\w-]*))\s*=\s*(?:"(?:[^"\\]|\\.)*"|[A-Za-z_][\w.]*)'
    r"\s*,?"
)


def dimension_keys(scope: str) -> frozenset[str]:
    """The keys of the scope's `dimensions = { ... }` map; empty when it has none. A
    `dimensions` that is not a plain map literal (a `merge(...)`, a local, a `for`
    expression) fails the test rather than reading as no dimensions."""
    attrs = list(re.finditer(r"\bdimensions\s*=", scope))
    if not attrs:
        return frozenset()
    snippet = scope[attrs[0].start() :].splitlines()[0]
    assert len(attrs) == 1, f"more than one dimensions attribute in one block: {snippet!r}"
    m = re.compile(r"dimensions\s*=\s*\{").match(scope, attrs[0].start())
    assert m, f"dimensions is not a map literal this test can read: {snippet!r}"
    body = body_at(scope, m.end())
    keys, i = set(), 0
    while body[i:].strip():
        pair = DIMENSION_PAIR.match(body, i)
        assert pair and pair.end() > i, (
            f"dimensions map has an entry this test cannot read: {body[i:].strip()!r}"
        )
        keys.add(pair.group(1) or pair.group(2))
        i = pair.end()
    return frozenset(keys)


def alarm_dimension_sets(metric: str) -> set[frozenset[str]]:
    """The dimension names each alarm on `metric` reads it with."""
    pat = reads(metric)
    return {
        dimension_keys(scope)
        for body in alarms_reading(metric).values()
        for scope in metric_scopes(body)
        if pat.search(scope)
    }


@pytest.mark.parametrize("metric", sorted(SERIES))
def test_an_alarm_reads_it_in_the_loom_platform_namespace(metric: str) -> None:
    found = alarms_reading(metric)
    assert found, f"no alarm in alarms.tf reads {metric}"
    values = simple_values()
    for name, body in found.items():
        ns = namespaces(body, values)
        resolved = [n for n in ns if n is not None]
        assert ns, f"alarm {name} on {metric} names no namespace"
        assert all(n == NAMESPACE for n in resolved), (
            f"alarm {name} on {metric} is in {resolved}, not {NAMESPACE}"
        )
        if not resolved:
            assert NAMESPACE in values.values() or f'"{NAMESPACE}"' in ALARMS.read_text(), (
                f"alarm {name} on {metric}: its namespace does not resolve to {NAMESPACE}"
            )


def test_every_loom_platform_metric_an_alarm_reads_is_a_section_5_3_series() -> None:
    """The reverse direction: no alarm in Loom/Platform reads a name that is neither a
    series the services export (§5.3's) nor one of the CloudWatch agent's host
    metrics (`disk_used_percent`, `mem_used_percent`, §6.9): a typo, or a series §5.3
    does not list."""
    values = simple_values()
    seen, unknown = 0, {}
    for name, body in alarm_blocks().items():
        if NAMESPACE not in namespaces(body, values):
            continue
        for m in re.finditer(r'\bmetric_name\s*=\s*"([^"]+)"', body):
            seen += 1
            if m.group(1) not in EXPORTED:
                unknown[name] = m.group(1)
    assert seen, f"no alarm in alarms.tf reads a metric in {NAMESPACE}"
    assert not unknown, f"alarms read {NAMESPACE} metrics no service exports: {unknown}"


def counter_form(name: str, body: str) -> str:
    if re.search(r"\b(RATE|DIFF)\s*\(", body):
        return "cumulative"
    if re.search(r'\b(statistic|stat)\s*=\s*"Sum"', body):
        return "delta"
    raise AssertionError(
        f'{name}: a counter alarm that neither sums deltas (statistic/stat = "Sum") nor '
        "uses RATE()/DIFF() metric math on cumulative values"
    )


def agent_states() -> str | None:
    """What the agent config says it sends counters as, if it says anything."""
    assert AGENT.is_file(), "deploy/cloudwatch-agent.json does not exist"
    words: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                words.append(str(k))
                walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, str):
            words.append(node)

    walk(json.loads(AGENT.read_text()))
    said = " ".join(words).lower()
    if "delta" in said:
        return "delta"
    if "cumulative" in said:
        return "cumulative"
    return None


@pytest.mark.parametrize("metric", COUNTERS)
def test_counter_alarms_use_delta_or_cumulative_math(metric: str) -> None:
    found = alarms_reading(metric)
    assert found, f"no alarm in alarms.tf reads {metric}"
    for name, body in found.items():
        counter_form(name, body)


def test_counter_math_is_one_choice_and_matches_the_agent_config() -> None:
    forms = {
        f"{name} ({metric})": counter_form(name, body)
        for metric in COUNTERS
        for name, body in alarms_reading(metric).items()
    }
    assert forms, "no alarm reads a counter of §5.3"
    kinds = set(forms.values())
    assert len(kinds) == 1, f"counter alarms mix delta and cumulative math: {forms}"
    stated = agent_states()
    assert stated is None or stated in kinds, (
        f"the agent config sends counters as {stated}, the alarms assume {kinds.pop()}"
    )


# ---------------------------------------------------------------- the agent's allowlist


def selectors() -> list[str]:
    assert AGENT.is_file(), "deploy/cloudwatch-agent.json does not exist"
    doc = json.loads(AGENT.read_text())
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k.endswith("metric_selectors") and isinstance(v, list):
                    found.extend(str(x) for x in v)
                walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    walk(doc)
    assert found, "cloudwatch-agent.json has no metric_selectors (the allowlist)"
    return found


@pytest.mark.parametrize("metric", sorted(SERIES))
def test_the_agent_allowlist_lets_it_through(metric: str) -> None:
    assert any(re.fullmatch(s, metric) or re.match(s, metric) for s in selectors()), (
        f"{metric} matches no metric_selectors entry"
    )


def test_the_allowlist_is_narrow() -> None:
    """Only §5.3's series (custom-metric cost, §6.9): no catch-all selector. Nor `up`: the
    agent never sends it (an untyped internal series), so a selector for it is dead."""
    for s in selectors():
        for probe in (
            "loom_gateway_requests_total",
            "loom_billing_usage_lag",
            "go_goroutines",
            "up",
        ):
            assert not re.match(s, probe), f"selector {s!r} also sends {probe}"


def test_the_prometheus_section_names_its_cluster() -> None:
    """Without `cluster_name` the agent's config translator looks up an EKS cluster name
    from the instance's tags (ec2:DescribeTags), which the instance role does not allow
    (§5.2 iam), so `fetch-config` fails validation and the agent never starts (Stage B,
    2026-12-02). Naming it skips the lookup."""
    prom = json.loads(AGENT.read_text())["logs"]["metrics_collected"]["prometheus"]
    assert isinstance(prom.get("cluster_name"), str) and prom["cluster_name"], prom


# The scrape jobs of `deploy/cloudwatch-prometheus.yml`, named after SERIES' owners.
JOBS = ("gateway", "billing", "poolmgr")


def owning_jobs(metric: str) -> tuple[str, ...]:
    return (SERIES[metric][0],)


def declaration_applies(decl: dict[str, Any], job: str) -> bool:
    """Whether an agent `metric_declaration` applies to a series of scrape job `job`: no
    `label_matcher` means every series; otherwise its `source_labels` (only `job` is
    understood here) must match it."""
    matcher = decl.get("label_matcher")
    if matcher is None:
        return True
    labels = decl.get("source_labels")
    assert labels == ["job"], (
        f"a declaration matches on source_labels {labels}; this test reads only ['job']"
    )
    return re.search(matcher, job) is not None


def agent_dimension_sets(metric: str, job: str) -> set[frozenset[str]]:
    """The dimension sets of every agent `metric_declaration` whose selectors match
    `metric` and whose job matcher matches `job`."""
    found: set[frozenset[str]] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            sels = node.get("metric_selectors")
            if (
                isinstance(sels, list)
                and any(re.fullmatch(s, metric) or re.match(s, metric) for s in sels)
                and declaration_applies(node, job)
            ):
                found.update(frozenset(d) for d in node.get("dimensions", []))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    walk(json.loads(AGENT.read_text()))
    return found


@pytest.mark.parametrize("metric", sorted(SERIES))
def test_the_agent_sends_exactly_the_dimension_sets_the_alarms_read(metric: str) -> None:
    """Each dimension set in a declaration is its own CloudWatch custom metric for every
    label value (or combination) the service exports, billed at $0.30 a month, and the
    services create their series at 0 at start, so each one bills all month even if
    nothing happens. A set no alarm reads (such as `[model, result]` beside `[result]`)
    only adds cost, so the agent sends exactly the sets the alarms read (user decision,
    2026-12-02; §6.9, §14). The breakdowns stay in Prometheus and Grafana on the box.
    A missing set would leave an alarm on a metric that never arrives: CloudWatch does
    not aggregate across dimensions, so the `[]` rollup must be sent to be read."""
    wanted = alarm_dimension_sets(metric)
    assert wanted, f"no alarm in alarms.tf reads {metric}"
    for job in owning_jobs(metric):
        sent = agent_dimension_sets(metric, job)
        assert sent == wanted, (
            f"{metric} (job {job}): the agent sends dimension sets "
            f"{sorted(map(sorted, sent))}, the alarms read {sorted(map(sorted, wanted))}"
        )


# ---------------------------------------------------------------- the services export it


def scrape(owner: str) -> tuple[str, Any]:
    """(the text exposition, the registry) of `owner` in-process."""
    from prometheus_client import generate_latest

    if owner == "gateway":
        from loom_gateway.metrics import GatewayMetrics

        reg = GatewayMetrics().registry
    elif owner == "poolmgr":
        from loom_poolmgr.metrics import PoolmgrMetrics

        reg = PoolmgrMetrics().registry
    else:
        from prometheus_client import REGISTRY

        for mod in ("metrics", "api", "webhooks", "worker"):
            importlib.import_module(f"loom_billing.{mod}")
        reg = REGISTRY
    return generate_latest(reg).decode(), reg


def label_names(text: str, reg: Any, metric: str) -> set[str]:
    """The label names of `metric`'s samples in the exposition. A labelled series with no
    child yet (its label values come from config or later events, such as a pool's model)
    has no sample, and only then are the names read from the collector (private API)."""
    names: set[str] = set()
    sampled = False
    for m in re.finditer(rf"^{re.escape(metric)}(?:\{{([^}}]*)\}})? ", text, re.M):
        sampled = True
        names |= set(re.findall(r'(\w+)="', m.group(1) or ""))
    if sampled:
        return names
    for collector in getattr(reg, "_collector_to_names", {}):
        cnames = reg._collector_to_names[collector]
        if metric in cnames or metric.removesuffix("_total") in cnames:
            return set(getattr(collector, "_labelnames", ()))
    raise AssertionError(f"{metric}: no sample and no collector in the registry")


@pytest.mark.parametrize("metric", sorted(SERIES))
def test_the_owning_service_exports_it_with_its_labels(metric: str) -> None:
    owner, kind, labels, initialised = SERIES[metric]
    text, reg = scrape(owner)
    assert re.search(rf"^# TYPE {re.escape(metric)} {kind}$", text, re.M), (
        f"{owner} does not export {metric} as a {kind}"
    )
    found = label_names(text, reg, metric)
    assert labels <= found, f"{metric}: labels {found}, expected {labels}"
    for label, values in initialised.items():
        for value in values:
            sample = rf'^{re.escape(metric)}\{{[^}}]*{label}="{re.escape(value)}"[^}}]*\}} '
            assert re.search(sample, text, re.M), (
                f'{metric}{{{label}="{value}"}} is not initialised at process start'
            )
    if metric in SAMPLED_ONCE_LOADED:
        assert re.search(rf"^# HELP {re.escape(metric)} ", text, re.M), (
            f"{owner} does not describe {metric} (no HELP line)"
        )
        assert any(metric in names for names in reg._collector_to_names.values()), (
            f"{metric}: no collector in the registry names it"
        )
    elif not labels:
        assert re.search(rf"^{re.escape(metric)} ", text, re.M), f"{metric} has no sample"


# ---------------------------------------------------------------- H1, the heartbeat

# H1's gauge per scrape job (alarm `h1_<job>`): unlabelled, owned by the job's service and
# sampled from the moment its metrics endpoint answers. The gateway and billing create
# theirs (a plain `Gauge`, 0 until set) before their endpoint starts; the pool manager
# serves its endpoint only after `start()` has set the CA expiry. Not the client
# certificate's expiry (SAMPLED_ONCE_LOADED): no sample before a certificate loads.
HEARTBEATS = {
    "gateway": "loom_gateway_settle_spool_depth",
    "billing": "loom_billing_stripe_unapplied_stale_events",
    "poolmgr": "loom_poolmgr_ca_expiry_seconds",
}


def test_every_scrape_job_has_a_heartbeat() -> None:
    assert set(HEARTBEATS) == set(JOBS)


@pytest.mark.parametrize("job", JOBS)
def test_h1_counts_the_datapoints_of_a_gauge_its_job_samples_from_start(job: str) -> None:
    """`h1_<job>` reads the SampleCount of the job's heartbeat gauge with no dimensions
    (the set the agent sends it with): one datapoint per scrape, none when the scrape
    fails or nothing scrapes. The gauge has a sample on a bare scrape of the service."""
    metric = HEARTBEATS[job]
    owner, kind, labels, _ = SERIES[metric]
    assert (owner, kind, labels) == (job, "gauge", set()), (
        f"{metric}: H1's gauge for {job} must be an unlabelled gauge {job} owns"
    )
    assert metric not in SAMPLED_ONCE_LOADED, f"{metric} has no sample until something loads"
    body = alarm_blocks().get(f"h1_{job}")
    assert body is not None, f"alarms.tf has no h1_{job}"
    pat = reads(metric)
    scopes = [s for s in metric_scopes(body) if pat.search(s)]
    assert scopes, f"h1_{job} does not read {metric}"
    assert {dimension_keys(s) for s in scopes} == {frozenset()}, (
        f"h1_{job} reads {metric} with dimensions; the agent sends it with none"
    )
    assert re.search(r'\b(statistic|stat)\s*=\s*"SampleCount"', body), (
        f"h1_{job} does not count datapoints (SampleCount)"
    )
    assert not reads("up").search(body), f"h1_{job} reads up, which the agent never sends"
    text, _ = scrape(owner)
    assert re.search(rf"^{re.escape(metric)} ", text, re.M), (
        f"{metric} has no sample at process start"
    )
