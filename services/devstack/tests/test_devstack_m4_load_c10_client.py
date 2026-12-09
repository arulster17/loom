"""C10 after the user's decision D3 (2026-12-09, docs/phase1-m4-spec.md §9 Q14): c3, the gateway
path's load client is its own process running the same program as the direct path's
(`m4_c10_direct`, as the driver's child: `Deps.local_module`); c2, the rule next to (b) on
each request's time outside the pod round trip; and what C10 now stores: every request's
client times on both paths and a time-stamped `docker stats` timeline of every container
for the whole item, in a records file beside the report. On the kit's fakes
(`devstack_m4_c10_kit`), plus the real local pipe of the program.
"""

from __future__ import annotations

import gzip
import json
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from devstack_m4_c10_kit import KEY, TOKEN, prompt, run_c10, setup, stats_lines, write_set

from loom_devstack import m4_c10_judge as judge
from loom_devstack import m4_items_load as load
from loom_devstack.acceptance import AcceptanceError

# ---------------------------------------------------------------------------- rule c2


def test_c10_misses_on_c2_when_b_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway path spends 20 ms outside the pod round trip at p95, the direct path
    3.5 ms: c2 misses (20 > 13.5) although (b), (c), (a) and (r) pass. A miss is a fail:
    no re-run."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch, {"oop_ms": 20.0})
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["verdict"] == "miss"
    (first,) = res.numbers["attempts"]
    assert first["rules"] == {"c": "pass", "r": "pass", "a": "pass", "b": "pass", "c2": "miss"}
    assert first["gates"]["c2"]["value"] == pytest.approx(20.0)
    assert first["gates"]["c2"]["bound"] == pytest.approx(13.5)
    assert any("c2 gateway out-of-pod p95 20.0 > 13.500" in n for n in res.notes), res.notes
    assert len(fake.calls) == 3 and len(box.direct_calls) == 3
    # Each repetition records its exact figures and the join; never a request id.
    gw = [r for r in first["reps"] if r["path"] == "gateway"]
    assert all(r["out_of_pod"]["missing"] == 0 and r["out_of_pod"]["joined"] > 0 for r in gw)
    text = json.dumps(res.numbers, default=str)
    assert "gw-1-" not in text and "d-1-" not in text
    # The other aggregation (all requests pooled) is recorded as information, not gated.
    assert first["c2_pooled"]["gated"] is False
    assert first["c2_pooled"]["diff_p95_ms"] == pytest.approx(16.5)


def test_c10_is_not_run_when_c2_cannot_join_a_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway's log lacks the requests' lines: c2 not run, C10 NOT RUN (never a pass,
    and no re-run: D3 adds no invalid trigger)."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.auto_log = False
    res = run_c10(ctx)
    assert res.status == "NOT RUN" and res.numbers["verdict"] == judge.NOT_RUN
    assert len(res.numbers["attempts"]) == 1 and len(fake.calls) == 3
    assert res.numbers["attempts"][0]["rules"]["c2"] == judge.C2_NOT_RUN
    assert "not in the gateway's log" in res.notes[-1]
    assert ctx.report.budget == []  # no re-run asked for


# ---------------------------------------------------------------------------- c3: the client


def test_a_failed_gateway_client_fails_c10_and_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway path's client process failed (its exec): the driver stops it, and C10
    fails, as a crash of the in-process generator did before; never an invalid attempt."""
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    real = load.DEPS.local_module

    def broken(name: str, *args: str, data: Any = None, timeout: float = 600) -> str:
        if args[0] == "c10-gateway":
            box.local_calls.append(list(args))
            raise AcceptanceError("python - c10-gateway: exit 1: failed: KeyError")
        return real(name, *args, data=data, timeout=timeout)  # type: ignore[no-any-return]

    monkeypatch.setattr(load.DEPS, "local_module", broken)
    res = run_c10(ctx)
    assert res.status == "FAIL" and "gateway-path client failed" in res.notes[-1]
    run_id = next(c[1] for c in box.local_calls if c[0] == "c10-gateway")
    assert box.stops == [run_id] and box.direct_calls == []
    assert res.numbers["attempts"] == []


@pytest.mark.parametrize("field", ["client_saturated_count", "t0_unix", "start_late_s", "requests"])
def test_a_gateway_client_without_a_figure_fails_c10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    ctx, _, fake, _ = setup(tmp_path, monkeypatch)
    real = fake.__call__

    def lacking(args: list[str], data: dict[str, Any]) -> str:
        doc = json.loads(real(args, data))
        doc.pop(field)
        return json.dumps(doc) + "\n"

    monkeypatch.setattr(
        load.DEPS,
        "local_module",
        _wrap(load.DEPS.local_module, "c10-gateway", lacking),
    )
    res = run_c10(ctx)
    assert res.status == "FAIL" and f"printed no {field}" in res.notes[-1]


@pytest.mark.parametrize(("late", "status"), [(0.5, "PASS"), (0.501, "FAIL"), (-0.1, "FAIL")])
def test_a_gateway_client_that_starts_late_fails_c10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: float, status: str
) -> None:
    """The window's observer (docker stats, the metrics snapshots behind (r) and (c)'s RTT
    term, the CPU and restart checks) is anchored to the planned start: a client that
    started more than `GATEWAY_START_LATE_MAX_S` later left the end of its load
    unobserved. C10 fails (a client failure, never an invalid attempt, never a pass)."""
    ctx, _, fake, _ = setup(tmp_path, monkeypatch)
    real = fake.__call__

    def started(args: list[str], data: dict[str, Any]) -> str:
        doc = json.loads(real(args, data))
        doc["start_late_s"] = late
        return json.dumps(doc) + "\n"

    monkeypatch.setattr(
        load.DEPS, "local_module", _wrap(load.DEPS.local_module, "c10-gateway", started)
    )
    res = run_c10(ctx)
    assert res.status == status, res.notes
    if status == "FAIL":
        assert "after its planned start" in res.notes[-1]
        assert res.numbers["attempts"] == [] and len(fake.calls) == 1


def _wrap(inner: Any, mode: str, fn: Any) -> Any:
    def call(name: str, *args: str, data: Any = None, timeout: float = 600) -> str:
        if args[0] == mode:
            return fn(list(args), data)  # type: ignore[no-any-return]
        return inner(name, *args, data=data, timeout=timeout)  # type: ignore[no-any-return]

    return call


@pytest.mark.parametrize(
    ("ids", "records", "message"),
    [
        (0, True, "read 0 request ids for 3 streams"),
        (3, False, "loom_bench is not this release's"),
    ],
)
def test_the_gateway_preflight_needs_the_request_ids_c2_joins_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ids: int, records: bool, message: str
) -> None:
    """Before any load: a gateway path whose client reads no request id (or a bench
    without the record a transport reads) could not measure c2: C10 fails at once."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.closed.ids = ids
    real = box.closed.__call__

    def answer(args: list[str], data: dict[str, Any]) -> str:
        doc = json.loads(real(args, data))
        doc["bench_records"] = records
        return json.dumps(doc) + "\n"

    wrapped = _wrap(load.DEPS.local_module, "c10-gateway-preflight", answer)
    monkeypatch.setattr(load.DEPS, "local_module", wrapped)
    res = run_c10(ctx)
    assert res.status == "FAIL" and any(message in n for n in res.notes), res.notes
    assert fake.calls == [] and box.direct_calls == []


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("two logged", "holds upstream_first_byte_ms for 2 of the 3"),
        ("no log", "holds upstream_first_byte_ms for 0 of the 3"),
        ("no ids printed", "printed no request ids"),
    ],
)
def test_the_gateway_preflight_finds_its_request_ids_in_the_gateways_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, message: str
) -> None:
    """The other half of c2's join, before any load: each preflight stream's request id in
    the gateway's log with its `upstream_first_byte_ms`. An unreadable log, or a gateway
    that does not log the field, fails C10 at once (not after a paid session's load as
    C10 NOT RUN). A missing id is looked for once more (the same log, read again)."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    if case == "two logged":
        box.closed.logged = 2
    elif case == "no log":
        box.log_lines = None
    else:
        real = box.closed.__call__

        def answer(args: list[str], data: dict[str, Any]) -> str:
            doc = json.loads(real(args, data))
            doc.pop("request_ids")
            return json.dumps(doc) + "\n"

        monkeypatch.setattr(
            load.DEPS,
            "local_module",
            _wrap(load.DEPS.local_module, "c10-gateway-preflight", answer),
        )
    res = run_c10(ctx)
    assert res.status == "FAIL" and any(message in n for n in res.notes), res.notes
    assert fake.calls == [] and box.direct_calls == []
    assert box.log_reads == (0 if case == "no ids printed" else 2)


def test_c2_reads_the_gateways_log_again_when_a_request_is_not_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first read of the gateway's log after a repetition lacks its request lines
    (Docker's log copier behind): the same range is read once more before c2 decides;
    with the lines there, nothing is missing."""
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    fake.hook = lambda data: setattr(box, "hide_reads", 1) if not fake.calls else None
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    reps = res.numbers["attempts"][0]["reps"]
    gw = [r for r in reps if r["path"] == "gateway"]
    assert gw[0]["out_of_pod"]["log_read_again"] is True
    assert gw[0]["out_of_pod"]["missing"] == 0
    assert all("log_read_again" not in r["out_of_pod"] for r in gw[1:])
    assert box.log_reads == 1 + 3 + 1  # the preflight's, one per repetition, one again


def test_the_direct_preflight_needs_its_records_joined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, fake, box = setup(tmp_path, monkeypatch)
    box.preflight["records_joined"] = 0
    res = run_c10(ctx)
    assert res.status == "FAIL" and "did not time each request" in res.notes[-1]
    assert fake.calls == []


def test_the_local_pipe_runs_the_program_with_its_data_on_stdin() -> None:
    """`Deps.local_module` for real: `python -` with the program and `M4_DATA` on stdin,
    as `PoolmgrExec.module` pipes it into the poolmgr container. A direct mode given the
    gateway's data (the key in it) fails with the exception's type only: the key is in
    neither argv nor the error."""
    deps = load.Deps()
    with pytest.raises(AcceptanceError) as e:
        deps.local_module(
            "m4_c10_direct",
            "c10-direct",
            "c10-0123456789abcdef",
            data={"base_url": "http://gateway:8080/v1", "api_key": KEY},
            timeout=120,
        )
    assert "exit 1" in str(e.value) and "failed: ValueError" in str(e.value)
    assert KEY not in str(e.value)
    with pytest.raises(AcceptanceError, match="exit 2"):
        deps.local_module("m4_c10_direct", "c10-nope", "c10-0123456789abcdef", data={})


# ---------------------------------------------------------------------------- what C10 stores


def test_c10_writes_its_records_file_beside_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every repetition's per-request rows on both paths (send to last token, tokens,
    status, the gateway's request id) and the docker-stats timeline of every container,
    gzipped JSON in `<acceptance dir>/c10/`, never `m4-*.json`; no key, token or prompt."""
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    res = run_c10(ctx)
    assert res.status == "PASS", res.notes
    rec = res.numbers["records_file"]
    assert rec["file"].startswith("c10/c10-8b-") and rec["file"].endswith(".json.gz")
    assert rec["repetitions"] == 6 and rec["request_rows"] > 0
    path = ctx.acceptance_dir / rec["file"]
    data = path.read_bytes()
    assert len(data) == rec["bytes"]
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    doc = json.loads(gzip.decompress(data))
    assert doc["format"] == load.RECORDS_FORMAT and doc["phase"] == "8b"
    reps = doc["repetitions"]
    assert sorted((r["path"], r["rep"]) for r in reps) == sorted(
        (p, n) for n in range(3) for p in ("gateway", "direct")
    )
    gw = next(r for r in reps if r["path"] == "gateway")
    fields = gw["table"]["fields"]
    assert {"sent_ms", "first_byte_ms", "first_token_ms", "last_token_ms", "x_request_id",
            "completion_tokens", "status"} <= set(fields)  # fmt: skip
    first = dict(zip(fields, gw["table"]["rows"][0], strict=True))
    assert first["x_request_id"].startswith("gw-")
    # The window observers' samples are the timeline's (every container, the other
    # project's too), time-stamped.
    tl = doc["stats_timeline"]
    assert len(tl["rows"]) == len(box.docker_calls) == 12
    assert all(r["source"] == "window" and r["t"] for r in tl["rows"])
    assert "other-web-1" in tl["rows"][0]["containers"]
    # Each repetition held the gap sampler from before its client started to its end.
    assert len(tl["held"]) == 6 and all(a <= b for a, b in tl["held"])
    text = gzip.decompress(data).decode()
    assert KEY not in text and TOKEN not in text and prompt(0, 0) not in text
    assert not list(ctx.acceptance_dir.glob("m4-*.json"))


def test_the_records_file_is_written_when_c10_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, _ = setup(tmp_path, monkeypatch, {"tpot": 0.050})
    res = run_c10(ctx)
    assert res.status == "FAIL" and res.numbers["records_file"]["repetitions"] == 6


def test_the_timeline_samples_between_windows_and_never_during_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gap sampler: a sample per tick while no window observer samples (one `docker
    stats` at a time on the box), none while one does; its thread stops on the event."""
    ctx, _, _, box = setup(tmp_path, monkeypatch)
    tl = load.StatsTimeline()
    tl.tick(ctx)
    tl.busy(1)
    tl.tick(ctx)
    tl.busy(-1)
    tl.tick(ctx)
    assert [r["source"] for r in tl.rows] == ["gap", "gap"] and len(box.docker_calls) == 2
    # The thread: its first tick, then the stop.
    seen = threading.Event()
    real = load.docker_stats_all

    def stats(c: Any) -> dict[str, dict[str, Any]]:
        seen.set()
        return real(c)

    monkeypatch.setattr(load, "docker_stats_all", stats)
    stop = threading.Event()
    t = threading.Thread(target=tl.run, args=(ctx, stop, 0.001), daemon=True)
    t.start()
    assert seen.wait(10)
    stop.set()
    t.join(10)
    assert not t.is_alive() and len(tl.rows) >= 3
    # A failed docker stats is recorded as an error, not a row.
    before = len(tl.rows)

    def failing(c: Any) -> dict[str, dict[str, Any]]:
        raise OSError("daemon busy")

    monkeypatch.setattr(load, "docker_stats_all", failing)
    tl.tick(ctx)
    assert len(tl.rows) == before and tl.errors == ["docker stats: OSError"]
    assert tl.summary()["errors"] == 1


def test_a_repetition_never_starts_while_a_gap_sample_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gap sample's `docker stats` is in flight when a repetition holds the sampler:
    `busy(+1)` returns only after that call ended, and no gap sample starts until the
    repetition releases it (never two docker stats at once, none in a repetition)."""
    ctx, _, _, _ = setup(tmp_path, monkeypatch)
    tl = load.StatsTimeline()
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def stats(c: Any) -> dict[str, dict[str, Any]]:
        calls.append("start")
        entered.set()
        assert release.wait(10)
        calls.append("end")
        return {}

    monkeypatch.setattr(load, "docker_stats_all", stats)
    ticking = threading.Thread(target=tl.tick, args=(ctx,), daemon=True)
    ticking.start()
    assert entered.wait(10)

    def hold() -> None:
        tl.busy(1)
        calls.append("held")

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    # `busy` raised the count at once, but cannot return before the call in flight ends.
    while tl.observing == 0:
        threading.Event().wait(0.001)
    assert "held" not in calls
    release.set()
    holder.join(10)
    ticking.join(10)
    assert not holder.is_alive() and not ticking.is_alive()
    assert calls == ["start", "end", "held"]
    tl.tick(ctx)  # held: no sample
    assert calls == ["start", "end", "held"] and len(tl.rows) == 1
    tl.busy(-1)
    tl.tick(ctx)
    assert calls[-2:] == ["start", "end"] and len(tl.rows) == 2


def test_the_local_rehearsal_counts_the_generator_in_the_drivers_cpu() -> None:
    """`rehearse --local`: the driver's sample at each planned offset gets the generator's
    slice that covers it; a sample no slice covers loses the entry (missing: invalid)."""
    rp = load.RepPlan(0, 0, [], [], 20.0, 2.0, 2.0, 30.0, 4, 1.0)
    obs = load.Observation()
    name = "loom-acceptance-local-driver"
    obs.samples = [{name: {"cpu_pct": 10.0}} for _ in range(4)]  # offsets 2, 7, 12, 17
    load.merge_generator_cpu(obs, rp, name, [50.0, 60.0, 70.0], [5.0, 10.0, 15.0])
    assert [s.get(name, {}).get("cpu_pct") for s in obs.samples] == [60.0, 70.0, 80.0, None]
    obs2 = load.Observation(planned_samples=1)
    obs2.samples = [{name: {"cpu_pct": 96.0}, "loom-gateway-1": {"cpu_pct": 1.0}}]
    obs2.sample_at = [0.0]
    load.merge_generator_cpu(obs2, rp, name, [], [])
    assert load.stats_missing(obs2) == [
        "missing stats sample: sample 0 has no acceptance container"
    ]


def test_the_local_driver_and_its_generator_at_the_limit_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver idle but its gateway client busy a whole core: under `--local` the
    acceptance rule (95% x 3 samples) still sees it, as it saw the in-process generator."""
    ctx, _, _, box = setup(tmp_path, monkeypatch, {"cpu": [99.0] * 4})
    ctx.args.local = True
    write_set(Path(ctx.args.requests_dir), "8b", duration=20.0)
    only_gw = "\n".join(ln for ln in stats_lines().splitlines() if "acceptance" not in ln)
    box.stats = [only_gw + "\n"]
    res = run_c10(ctx)
    assert res.numbers["verdict"] == "not measured", res.numbers["verdict"]
    assert any("the acceptance container sat at its CPU limit" in n for n in res.notes)
