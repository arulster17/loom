"""The serving pod's traffic warm-up and compile probe (`loom_poolmgr/scripts/pod_warmup.py`;
part 2 of the fix for the C10 FAIL of 2026-12-10, Cause A: vLLM 0.30.0 stopped to
JIT-compile sampling kernels the first time a sampled request shared a batch with greedy
ones).

Run in-process against a threaded stand-in engine (an HTTP server on a port it binds
itself; streams are HTTP/1.1 chunked server-sent events, as uvicorn sends them), so every
test runs on Linux and native Windows. The stand-in has no GPU and compiles nothing: it
shows the warm-up's logic, not that real vLLM compiles every key before ready (only a
paid pod shows that). No sleep synchronises a test: the stand-in's greedy stream makes a
chunk every 2 ms (its token time) until the client drops it, and each W1 item's stream
holds after its first chunk until a /metrics read has come in, so the co-scheduling
checks see the same order on any machine.

- every matrix body carries its fields (W1's six sampled items, every logprobs class on
  chat and completions, echo, each W3 field, alone and beside a greedy stream);
- W1's co-scheduling passes while G runs and fails, exit 3 naming the item, when G ends
  early, `vllm:num_requests_running` stays 1, or `vllm:num_preemptions_total` moves;
- P fails, exit 2 naming the file or kernel, on a file written under the engine's home
  during P, a "during inference" line, or a compiler process in the engine's session;
  `usage_stats.json` alone passes; P runs once (no second pass); a walk past its bound
  cannot pass (exit 6);
- the probe's batch sizes follow the SM count the engine logs;
- no prompt or completion text reaches stdout or stderr;
- a refused echo is recorded, any other refusal fails (exit 4); the deadline is exit 5.
"""

from __future__ import annotations

import base64
import http.server
import io
import json
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from loom_poolmgr import scripts
from loom_poolmgr.scripts import pod_warmup as pw

COMPLETION_TEXT = "STANDIN-COMPLETION-TEXT"
WAIT_S = 60.0  # a bound for a broken stand-in or warm-up; each wait ends on what it waits for
ENGINE_PID = 4242
PLUGIN_LINE = (
    "(EngineCore pid=4242) INFO 12-10 20:20:49 [__init__.py:1] loom-sampler-warmup registered"
    " kernels=4 keys=120 per_kernel=20,20,20,60 num_sm=142 max_num_seqs=256\n"
)
# The probe's sizes on 142 SMs (the L40S): every S edge of vLLM 0.30.0's
# `_topp_split_count` (S=32 up to 4 rows, 16 to 8, 8 to 17, 4 to 35, 2 to 64) and the
# 64-row edge are in the plan's fixed list, so nothing is added.
SIZES_142 = [1, 2, 3, 4, 5, 8, 9, 16, 17, 18, 32, 35, 36, 48, 64, 65, 80]


class StandIn:
    """A threaded stand-in vLLM: /metrics (running = requests in flight), completions and
    chat, streamed or not. Options:
    - `end_g_on_item`: the greedy stream G sends only `G_MIN_CHUNKS` chunks, then [DONE]
      as soon as a W1 item arrives (so no chunk of G can follow the item's reply);
    - `running_stuck`: /metrics always says one request runs;
    - `preempt_on_item`: each W1 item moves the preemption counter;
    - `no_preemptions`: /metrics has no preemption counter;
    - `refuse`: answer 400 to bodies holding any of these field names;
    - `probe_files`: paths (under the home) written when the first probe request comes;
    - `probe_log`: a line appended to the engine log then;
    - `warm_file`: a path (under the home) written when the first W2 request comes;
    - `http10`: answer POSTs as HTTP/1.0 (no chunks; the answer ends when the connection
      closes), as the pod-root test's stand-in engine does."""

    def __init__(self, tmp: Path, **opts: Any) -> None:
        tmp.mkdir(parents=True)
        self.home = tmp / "home"
        self.tmpdir = tmp / "tmp"
        self.home.mkdir()
        self.tmpdir.mkdir()
        (self.home / "startup.bin").write_bytes(b"compiled at start")
        self.log = tmp / "engine.log"
        self.log.write_text(
            "(EngineCore pid=4242) INFO start\n" + opts.pop("log_head", PLUGIN_LINE)
        )
        self.proc = tmp / "proc"
        (self.proc / str(ENGINE_PID)).mkdir(parents=True)
        (self.proc / str(ENGINE_PID) / "stat").write_text(
            f"{ENGINE_PID} (vllm serve) S 1 {ENGINE_PID} {ENGINE_PID} 0 -1 0\n"
        )
        self.opts = opts
        self.cond = threading.Condition()
        self.bodies: list[tuple[str, dict[str, Any]]] = []
        self.running = 0
        self.metrics_reads = 0
        self.preemptions = 0
        self.g_end = threading.Event()
        self.stopping = threading.Event()
        self.probe_seen = False
        self.warm_seen = False
        self.server = self._server()
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _server(self) -> http.server.ThreadingHTTPServer:
        standin = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:
                pass

            def _send(self, status: int, doc: Any, ctype: str = "application/json") -> None:
                raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _chunk(self, data: bytes) -> None:
                if standin.opts.get("http10"):
                    self.wfile.write(data)  # no framing: the end is the connection's
                else:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()

            def _event(self, doc: Any) -> None:
                self._chunk(b"data: " + json.dumps(doc).encode() + b"\n\n")

            def do_GET(self) -> None:
                assert self.headers["User-Agent"] == pw.USER_AGENT
                with standin.cond:
                    standin.metrics_reads += 1
                    running = 1 if standin.opts.get("running_stuck") else standin.running
                    pre = standin.preemptions
                    standin.cond.notify_all()
                lines = [
                    f'vllm:num_requests_running{{model_name="m"}} {running}.0',
                    'vllm:num_requests_waiting{model_name="m"} 0.0',
                ]
                if not standin.opts.get("no_preemptions"):
                    lines.append(f'vllm:num_preemptions_total{{model_name="m"}} {pre}.0')
                self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain")

            def do_POST(self) -> None:
                assert self.headers["User-Agent"] == pw.USER_AGENT
                if standin.opts.get("http10"):
                    self.protocol_version = "HTTP/1.0"
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with standin.cond:
                    standin.bodies.append((self.path, data))
                    standin.running += 1
                    reads_at_start = standin.metrics_reads
                try:
                    standin.side_effects(data)
                    refused = set(standin.opts.get("refuse", ())) & set(data)
                    if refused:
                        self._send(400, {"error": {"message": f"refused {sorted(refused)}"}})
                    elif data.get("stream"):
                        self._stream(data, reads_at_start)
                    else:
                        self._answer(data)
                except OSError:
                    self.close_connection = True  # the client dropped the stream
                finally:
                    with standin.cond:
                        standin.running -= 1
                        standin.cond.notify_all()

            def _answer(self, data: dict[str, Any]) -> None:
                n = int(data.get("n", 1))
                if self.path.endswith("/chat/completions"):
                    choice: dict[str, Any] = {"message": {"content": COMPLETION_TEXT}}
                else:
                    choice = {"text": COMPLETION_TEXT}
                usage = {"completion_tokens": int(data["max_tokens"]) * n}
                self._send(200, {"choices": [choice] * n, "usage": usage})

            def _stream(self, data: dict[str, Any], reads_at_start: int) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if not standin.opts.get("http10"):
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                token = {"choices": [{"text": COMPLETION_TEXT}]}
                greedy = data.get("temperature") == 0 and data["max_tokens"] == pw.G_MAX_TOKENS
                if greedy and standin.opts.get("end_g_on_item"):
                    for _ in range(pw.G_MIN_CHUNKS):
                        self._event(token)
                    standin.g_end.wait(WAIT_S)
                elif greedy:
                    # G: a token every 2 ms (the stand-in's token time) until dropped.
                    while not standin.stopping.is_set():
                        self._event(token)
                        standin.stopping.wait(0.002)
                else:
                    standin.g_end.set()
                    if standin.opts.get("preempt_on_item"):
                        with standin.cond:
                            standin.preemptions += 1
                    self._event(token)
                    # Held until a /metrics read came in after this request did.
                    with standin.cond:
                        standin.cond.wait_for(
                            lambda: standin.metrics_reads > reads_at_start, timeout=WAIT_S
                        )
                    for _ in range(int(data["max_tokens"]) - 1):
                        self._event(token)
                self._chunk(b"data: [DONE]\n\n")
                self._chunk(b"")
                self.close_connection = True

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 256  # 80 requests at once, as uvicorn takes them

        return Server(("127.0.0.1", 0), Handler)

    def side_effects(self, data: dict[str, Any]) -> None:
        with self.cond:
            first_probe = data["max_tokens"] == pw.P_MAX_TOKENS and not self.probe_seen
            first_warm = data["max_tokens"] == pw.W2_MAX_TOKENS and not self.warm_seen
            self.probe_seen = self.probe_seen or first_probe
            self.warm_seen = self.warm_seen or first_warm
        if first_probe:
            for rel in self.opts.get("probe_files", ()):
                path = self.home / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            if "probe_log" in self.opts:
                with self.log.open("a") as f:
                    f.write(self.opts["probe_log"] + "\n")
        if first_warm and "warm_file" in self.opts:
            path = self.home / self.opts["warm_file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")

    def argv(self, mode: str, deadline_in_s: float = 4 * WAIT_S) -> list[str]:
        import time

        return [
            mode,
            "--port",
            str(self.port),
            "--model",
            "qwen3-8b",
            "--engine-pid",
            str(ENGINE_PID),
            "--engine-log",
            str(self.log),
            "--watch",
            f"{self.home},{self.tmpdir}",
            "--deadline",
            str(time.time() + deadline_in_s),
            "--stall-s",
            str(WAIT_S),
            "--proc",
            str(self.proc),
        ]

    def run(self, mode: str, **kw: Any) -> Result:
        out, err = io.StringIO(), io.StringIO()
        rc = pw.main(self.argv(mode, **kw), out, err)
        return Result(rc, out.getvalue(), err.getvalue())

    def sent(self, **fields: Any) -> list[dict[str, Any]]:
        """The bodies received that hold all of `fields`."""
        with self.cond:
            bodies = [b for _, b in self.bodies]
        return [b for b in bodies if all(k in b and b[k] == v for k, v in fields.items())]


class Result:
    def __init__(self, rc: int, out: str, err: str) -> None:
        self.rc = rc
        self.out = out
        self.err = err
        self.records = [json.loads(line) for line in out.splitlines()]

    def kind(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.records if r["kind"] == kind]

    def error(self) -> str:
        lines = [x for x in self.err.splitlines() if x.startswith("loom-warmup-error ")]
        assert lines, self.err
        return lines[-1].removeprefix("loom-warmup-error ")


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Any]:
    made: list[StandIn] = []

    def _make(**opts: Any) -> StandIn:
        s = StandIn(tmp_path / f"e{len(made)}", **opts)
        made.append(s)
        s.thread.start()
        return s

    yield _make
    for s in made:
        s.stopping.set()
        s.server.shutdown()
        s.server.server_close()


# ---------------------------------------------------------------------------- the clean path


def test_a_clean_engine_passes_the_warm_up_then_the_probe(make: Any) -> None:
    e = make()
    warm = e.run("warm")
    assert warm.rc == 0, warm.err
    [line] = [x for x in warm.err.splitlines() if x.startswith("loom-sys ")]
    assert line.startswith("loom-sys traffic_warm ok items="), line
    assert "refused=0" in line and "new_files=0" in line and "kernels=none" in line
    [result] = warm.kind("result")
    assert result["ok"] is True and result["exit"] == 0
    cosched = [r["cosched"] for r in warm.kind("item") if r["group"] == "W1"]
    assert len(cosched) == 6
    for c in cosched:
        assert c["g_chunk_before"] and c["g_chunk_after"] and c["read_during_item"]
        assert c["running"] >= 2 and c["preemptions_moved"] == 0

    probe = e.run("probe")
    assert probe.rc == 0, probe.err
    [sizes] = probe.kind("sizes")
    assert sizes["sizes"] == SIZES_142
    assert sizes["num_sm"] == [142] and sizes["max_num_seqs"] == [256]
    rounds = len(SIZES_142) + len(pw.K_ONLY_SIZES) + len(pw.P_ONLY_SIZES) + len(pw.SEEDED_SIZES)
    assert len(probe.kind("round")) == rounds
    assert all(r["statuses"] == {"200": r["b"]} for r in probe.kind("round"))
    lines = [x for x in probe.err.splitlines() if x.startswith("loom-sys ")]
    assert len(lines) == 1 and lines[0].startswith(f"loom-sys compile_probe clean rounds={rounds} ")
    [files] = probe.kind("files")
    assert files["offending"] == [] and files["inference"] == [] and files["compilers"] == []
    assert files["proc_looks"] >= 2
    # The compile guard's baseline (part 3), on stderr for serve_engine and in the record:
    # before P's first round, and the engine log's size at P's end.
    [mark] = [x for x in probe.err.splitlines() if x.startswith("loom-warmup-mark ")]
    m = re.fullmatch(r"loom-warmup-mark since=(\d+\.\d{6}) log_offset=(\d+)", mark)
    assert m, mark
    assert float(m.group(1)) == pytest.approx(files["guard_since"], abs=1e-6)
    assert int(m.group(2)) == files["log_end"] == e.log.stat().st_size
    first_round = min(r["t"] for r in probe.kind("round"))
    assert files["guard_since"] <= first_round + 0.001  # (`t` is rounded to 1 ms)


def test_the_greedy_stream_is_dropped_when_the_answer_owns_the_connection(make: Any) -> None:
    """An HTTP/1.0 answer (or `Connection: close`) makes http.client hand the socket to
    the response and drop the connection's reference to it. Dropping G must still reach
    that socket, or G runs on and the engine never goes idle (the pod-root test's
    stand-in answers so, and every warm-up there ran into the start's deadline)."""
    e = make(http10=True)
    warm = e.run("warm")
    assert warm.rc == 0, warm.err
    gs = warm.kind("g")
    assert [g["name"] for g in gs] == ["w1_g", "w3_g"], gs
    assert all(g["error"] is None for g in gs), gs
    with e.cond:
        assert e.running == 0


def test_every_matrix_body_carries_its_fields(make: Any) -> None:
    e = make()
    assert e.run("warm").rc == 0
    # W1: each sampled item streamed with ignore_eos beside the greedy stream.
    g = e.sent(temperature=0, ignore_eos=True, stream=True, max_tokens=4096)
    assert len(g) == 2  # W1's G and W3's
    w1 = [b for b in e.sent(stream=True, max_tokens=pw.W1_MAX_TOKENS, ignore_eos=True)]
    assert [{k: v for k, v in b.items() if k not in ("model", "prompt", "max_tokens",
            "stream", "ignore_eos")} for b in w1] == [
        {},
        {"seed": 1234},
        {"temperature": 0.7, "top_p": 1, "top_k": -1},
        {"temperature": 0, "presence_penalty": 0.5},
        {"top_k": -1, "top_p": 0.9},
        {"top_k": 20, "top_p": 1},
    ]  # fmt: skip
    classes = [0, 1, 2, 3, 4, 7, 8, 14, 15, 16, 20]
    chat = [b["top_logprobs"] for b in e.sent(logprobs=True, max_tokens=2) if "messages" in b]
    assert chat == classes
    comp = [b["logprobs"] for b in e.sent(max_tokens=2) if "prompt" in b and "echo" not in b]
    assert comp == classes
    assert len(e.sent(echo=True, logprobs=1, max_tokens=2)) == 1
    # W3: each field alone, then again beside a running G.
    for fields in (
        {"min_p": 0.1},
        {"frequency_penalty": 0.5},
        {"presence_penalty": 0.5, "max_tokens": 8},
        {"repetition_penalty": 1.1},
        {"logit_bias": {"0": -1}},
        {"min_tokens": 2, "stop_token_ids": [0]},
        {"n": 4},
        {"n": 16},
        {"response_format": {"type": "json_object"}},
        {"temperature": 1.3, "top_k": -1, "top_p": 1},
        {"tool_choice": "required"},
    ):
        assert len(e.sent(**fields)) == 2, fields
    [schema, _] = [
        b for b in e.sent() if (b.get("response_format") or {}).get("type") == "json_schema"
    ]
    assert schema["response_format"]["json_schema"]["schema"]["required"] == ["city"]
    [tools, _] = e.sent(tool_choice="required")
    assert tools["tools"][0]["function"]["name"] == "get_weather" and "messages" in tools
    assert tools["max_tokens"] == pw.TOOLS_MAX_TOKENS


def test_no_prompt_or_completion_text_is_logged(make: Any) -> None:
    e = make()
    warm, probe = e.run("warm"), e.run("probe")
    assert warm.rc == 0 and probe.rc == 0
    for text in (warm.out, warm.err, probe.out, probe.err):
        assert COMPLETION_TEXT not in text
        assert pw.PROMPT not in text
        assert '"prompt"' not in text and '"messages"' not in text


def test_the_warm_up_records_the_files_it_makes_and_their_kernels(make: Any) -> None:
    e = make(warm_file="triton/abc/_topk_log_softmax_kernel.cubin")
    warm = e.run("warm")
    assert warm.rc == 0, warm.err
    [files] = warm.kind("files")
    assert files["kernels"] == ["_topk_log_softmax_kernel"]
    assert "kernels=_topk_log_softmax_kernel" in warm.err


# ---------------------------------------------------------------------------- W1 not shown


@pytest.mark.parametrize(
    ("opts", "why"),
    [
        ({"end_g_on_item": True}, "G ended or sent no chunk after its reply"),
        ({"running_stuck": True}, "vllm:num_requests_running was 1 during it"),
        ({"preempt_on_item": True}, "vllm:num_preemptions_total moved by 1"),
        ({"no_preemptions": True}, "the engine exposes no vllm:num_preemptions_total"),
    ],
)
def test_co_scheduling_not_shown_fails_naming_the_item(make: Any, opts: Any, why: str) -> None:
    e = make(**opts)
    warm = e.run("warm")
    assert warm.rc == pw.EXIT_COSCHED, warm.err
    assert warm.error().startswith("w1_default: "), warm.error()
    assert why in warm.error()
    [result] = warm.kind("result")
    assert result["ok"] is False and result["exit"] == 3


# ---------------------------------------------------------------------------- P must be clean


def test_a_file_written_during_the_probe_fails_it_and_is_named_and_never_retried(
    make: Any,
) -> None:
    e = make(probe_files=["triton/f00/_topk_topp_kernel.cubin"])
    probe = e.run("probe")
    assert probe.rc == pw.EXIT_COMPILE, probe.err
    assert "kernels _topk_topp_kernel" in probe.error()
    assert "_topk_topp_kernel.cubin" in probe.error()
    assert not [x for x in probe.err.splitlines() if x.startswith("loom-sys compile_probe")]
    # No baseline for the compile guard from a probe that failed.
    assert not [x for x in probe.err.splitlines() if x.startswith("loom-warmup-mark")]
    # One pass: every planned round once, the file written by the first round only.
    rounds = probe.kind("round")
    assert len(rounds) == len({(r["name"], r["b"]) for r in rounds})
    assert len(rounds) == len(SIZES_142) + 4 + 4 + 3


def test_usage_stats_json_alone_passes_the_probe(make: Any) -> None:
    e = make(probe_files=["vllm/usage_stats.json"])
    probe = e.run("probe")
    assert probe.rc == 0, probe.err
    [files] = probe.kind("files")
    assert [Path(p).name for p in files["new"]] == ["usage_stats.json"]
    assert files["offending"] == []


def test_a_during_inference_line_fails_the_probe(make: Any) -> None:
    e = make(
        probe_log=(
            "(EngineCore pid=4242) WARNING 12-10 20:25:40 [jit_monitor.py:141] Triton kernel"
            " JIT compilation during inference: _gumbel_sample_kernel. This causes a latency"
            " spike; consider extending warmup to cover this shape/config."
        )
    )
    probe = e.run("probe")
    assert probe.rc == pw.EXIT_COMPILE, probe.err
    assert probe.error() == "kernels _gumbel_sample_kernel"


def test_a_compiler_process_in_the_engines_session_fails_the_probe(make: Any) -> None:
    e = make()
    (e.proc / "4300").mkdir()
    (e.proc / "4300" / "stat").write_text(f"4300 (ptxas) R {ENGINE_PID} 1 {ENGINE_PID} 0 -1 0\n")
    (e.proc / "4301").mkdir()  # another session's compiler is not the engine's
    (e.proc / "4301" / "stat").write_text("4301 (ptxas) R 1 4301 4301 0 -1 0\n")
    probe = e.run("probe")
    assert probe.rc == pw.EXIT_COMPILE, probe.err
    assert probe.error() == "compiler processes ptxas"


def test_a_walk_past_its_bound_cannot_pass(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    e = make()
    for i in range(5):
        (e.tmpdir / f"f{i}").write_text("x")
    monkeypatch.setattr(pw, "WATCH_MAX_ENTRIES", 3)
    probe = e.run("probe")
    assert probe.rc == pw.EXIT_UNCHECKED, probe.err
    assert "the file walk passed 3 entries" in probe.error()


# ---------------------------------------------------------------------------- answers, time


def test_a_refused_echo_is_recorded_any_other_refusal_fails(make: Any) -> None:
    echo = make(refuse=["echo"])
    warm = echo.run("warm")
    assert warm.rc == 0, warm.err
    [item] = [r for r in warm.kind("item") if r["name"] == "w2_completions_echo_logprobs_1"]
    assert item["refused"] is True and item["status"] == 400
    assert "refused=1" in warm.err

    other = make(refuse=["min_p"])
    warm = other.run("warm")
    assert warm.rc == pw.EXIT_ENGINE, warm.err
    assert warm.error().startswith("w3_min_p: HTTP 400")


def test_the_deadline_ends_it(make: Any) -> None:
    e = make()
    warm = e.run("warm", deadline_in_s=-1)
    assert warm.rc == pw.EXIT_DEADLINE, warm.err
    assert "deadline" in warm.error()


def test_a_usage_error() -> None:
    err = io.StringIO()
    assert pw.main(["warm", "--port"], io.StringIO(), err) == pw.EXIT_USAGE
    assert pw.main(["neither"], io.StringIO(), err) == pw.EXIT_USAGE
    assert "loom-warmup-error usage" in err.getvalue()


# ---------------------------------------------------------------------------- sizes, delivery


def test_the_probe_sizes_follow_the_sm_count_the_engine_logs() -> None:
    assert [pw.split_count(b, 142) for b in (1, 4, 5, 8, 9, 17, 18, 35, 36, 64)] == [
        32, 32, 16, 16, 8, 8, 4, 4, 2, 2,
    ]  # fmt: skip
    assert pw.probe_sizes([142]) == SIZES_142
    assert pw.probe_sizes([]) == list(pw.BASE_SIZES)
    # 132 SMs (an H100 SXM, NVIDIA's figure): S=4 up to 33 rows, 2 from 34.
    assert pw.probe_sizes([132]) == sorted({*SIZES_142, 33, 34})
    facts = pw.plugin_facts(
        "(Worker_TP0 pid=7) INFO loom-sampler-warmup registered kernels=4 keys=9"
        " per_kernel=1,2,3,3 num_sm=132 max_num_seqs=128\n"
        "(Worker_TP1 pid=8) INFO loom-sampler-warmup registered kernels=4 keys=9"
        " per_kernel=1,2,3,3 num_sm=132 max_num_seqs=128\n"
        "num_sm=7 on a line that is not the plugin's\n"
    )
    assert facts == {"num_sm": [132], "max_num_seqs": [128]}


def test_without_the_plugin_line_the_probe_uses_the_fixed_list(make: Any) -> None:
    e = make(log_head="")
    probe = e.run("probe")
    assert probe.rc == 0, probe.err
    [sizes] = probe.kind("sizes")
    assert sizes["sizes"] == list(pw.BASE_SIZES) and sizes["num_sm"] is None
    assert sizes["sizes_from"] == "fixed list (no plugin line)"


@pytest.mark.skipif(
    sys.platform == "win32", reason="a Windows command line holds at most 32767 characters"
)
def test_the_source_as_serve_engine_runs_it(make: Any) -> None:
    """`python3 -I -c <source> warm|probe ...`, the delivered form, as a process."""
    e = make()
    source = scripts.warmup_source()
    for phase, line in (
        ("warm", "loom-sys traffic_warm ok "),
        ("probe", "loom-sys compile_probe clean "),
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-c", source, *e.argv(phase)],
            capture_output=True,
            text=True,
            timeout=4 * WAIT_S,
        )
        assert proc.returncode == 0, proc.stderr
        assert any(x.startswith(line) for x in proc.stderr.splitlines()), proc.stderr
        kinds = [json.loads(x)["kind"] for x in proc.stdout.splitlines()]
        assert kinds[0] == "start" and kinds[-1] == "result", kinds


def test_serve_engine_gets_this_files_source() -> None:
    source = Path(pw.__file__).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert base64.b64decode(scripts.warmup_b64()).decode() == source
    assert "\n" not in scripts.warmup_b64()
    # serve_engine passes the source as one argument (`python3 -I -c <source>`): Linux
    # refuses one longer than MAX_ARG_STRLEN, 32 pages of 4 KiB (include/uapi/linux/binfmts.h).
    assert len(source.encode()) < 32 * 4096
    rendered = scripts.render(
        "serve_engine", **{n: "x" for n in scripts.required_vars("serve_engine")}
    )
    assert "WARMUP_B64" in scripts.required_vars("serve_engine")
    assert scripts.script_var(rendered, "WARMUP_B64") == "x"
