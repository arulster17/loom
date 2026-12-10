import random
import statistics
from dataclasses import dataclass

import pytest

from loom_bench.mock.config import MockConfig
from loom_bench.mock.sim import (
    SimRequest,
    SimSequence,
    Simulator,
    VirtualClock,
    prompt_block_hashes,
)
from loom_bench.tokenize import SimpleTokenizer

TOK = SimpleTokenizer()


@dataclass
class RunResult:
    seqs: list[SimSequence]
    elapsed_s: float
    sim: Simulator

    @property
    def mean_ttft(self) -> float:
        return statistics.mean(s.first_token_s - s.arrival_s for s in self.seqs)

    @property
    def mean_tpot(self) -> float:
        return statistics.mean(
            (s.finished_s - s.first_token_s) / (s.num_output - 1) for s in self.seqs
        )

    @property
    def output_tps(self) -> float:
        return sum(s.num_output for s in self.seqs) / self.elapsed_s


def closed_loop(
    config: MockConfig, concurrency: int, n_requests: int, prompt: int, output: int
) -> RunResult:
    clock = VirtualClock()
    sim = Simulator(config, clock)
    done: list[SimSequence] = []
    submitted = 0

    def submit() -> None:
        nonlocal submitted
        sim.add(SimRequest(prompt_tokens=prompt, output_tokens=output))
        submitted += 1

    for _ in range(min(concurrency, n_requests)):
        submit()
    while sim.has_work:
        plan = sim.schedule()
        assert plan is not None
        clock.advance(plan.duration_s)
        for seq in sim.finish_step(plan):
            if seq.finished:
                done.append(seq)
                if submitted < n_requests:
                    submit()
    return RunResult(done, clock.now, sim)


def run_one(sim: Simulator, clock: VirtualClock, request: SimRequest) -> SimSequence:
    seq = sim.add(request)
    while not seq.finished:
        plan = sim.schedule()
        assert plan is not None
        clock.advance(plan.duration_s)
        sim.finish_step(plan)
    return seq


CFG = MockConfig(max_num_seqs=32, max_batched_tokens=2048, kv_capacity_tokens=1 << 20)


def test_latency_rises_with_concurrency():
    low = closed_loop(CFG, concurrency=1, n_requests=8, prompt=256, output=64)
    mid = closed_loop(CFG, concurrency=16, n_requests=64, prompt=256, output=64)
    high = closed_loop(CFG, concurrency=128, n_requests=256, prompt=256, output=64)
    assert low.mean_tpot < mid.mean_tpot < high.mean_tpot
    assert low.mean_ttft < mid.mean_ttft < high.mean_ttft
    # Beyond max_num_seqs requests queue, so TTFT grows much faster than TPOT.
    assert high.mean_ttft > 5 * mid.mean_ttft


def test_throughput_saturates():
    tps = {
        c: closed_loop(CFG, concurrency=c, n_requests=4 * c, prompt=128, output=64).output_tps
        for c in (1, 8, 32, 64, 128)
    }
    assert tps[8] > 4 * tps[1]
    assert tps[32] > tps[8]
    # Capped at max_num_seqs=32: more clients add queueing, not throughput.
    assert tps[128] == pytest.approx(tps[32], rel=0.1)
    assert tps[64] == pytest.approx(tps[32], rel=0.1)


def test_step_cost_model():
    cfg = MockConfig(step_base_ms=10, decode_ms_per_seq=1, prefill_ms_per_token=0.5, time_scale=2)
    sim = Simulator(cfg, VirtualClock())
    sim.add(SimRequest(prompt_tokens=100, output_tokens=3))
    plan = sim.schedule()
    assert (plan.num_prefill_tokens, plan.num_decode_seqs) == (100, 0)
    assert plan.duration_s == pytest.approx((10 + 50) / 1000 * 2)
    sim.finish_step(plan)
    plan = sim.schedule()
    assert (plan.num_prefill_tokens, plan.num_decode_seqs) == (0, 1)
    assert plan.duration_s == pytest.approx((10 + 1) / 1000 * 2)


def test_chunked_prefill_respects_token_budget():
    cfg = MockConfig(max_batched_tokens=512)
    clock = VirtualClock()
    sim = Simulator(cfg, clock)
    seq = sim.add(SimRequest(prompt_tokens=1300, output_tokens=2))
    chunks = []
    while not seq.finished:
        plan = sim.schedule()
        chunks.append(plan.num_prefill_tokens)
        clock.advance(plan.duration_s)
        sim.finish_step(plan)
    assert chunks == [512, 512, 276, 0]
    assert seq.num_output == 2


def test_max_num_seqs_limits_running():
    cfg = MockConfig(max_num_seqs=4)
    sim = Simulator(cfg, VirtualClock())
    for _ in range(10):
        sim.add(SimRequest(prompt_tokens=10, output_tokens=5))
    sim.schedule()
    assert (sim.num_running, sim.num_waiting) == (4, 6)


def text(n: int, seed: int) -> str:
    return TOK.random_text(n, random.Random(seed))


def request_for(prompt: str) -> SimRequest:
    pieces = TOK.pieces(prompt)
    return SimRequest(
        prompt_tokens=len(pieces), output_tokens=4, block_hashes=prompt_block_hashes(pieces, 16)
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_prefix_cache_skips_prefill(enabled):
    clock = VirtualClock()
    sim = Simulator(MockConfig(prefix_caching=enabled), clock)
    prefix = text(1000, seed=1)
    first = request_for(prefix + " " + text(100, seed=2))
    second = request_for(prefix + " " + text(100, seed=3))
    a = run_one(sim, clock, first)
    b = run_one(sim, clock, second)
    assert a.num_cached_tokens == 0
    ttft_a = a.first_token_s - a.arrival_s
    ttft_b = b.first_token_s - b.arrival_s
    if enabled:
        assert b.num_cached_tokens == 1000 // 16 * 16
        assert ttft_b < 0.3 * ttft_a
        assert sim.stats.prefix_cache_hits == b.num_cached_tokens
        assert sim.stats.prefix_cache_queries == first.prompt_tokens + second.prompt_tokens
    else:
        assert b.num_cached_tokens == 0
        assert ttft_b == pytest.approx(ttft_a)
        assert sim.stats.prefix_cache_queries == 0


def test_prefix_cache_identical_prompt_recomputes_last_block():
    clock = VirtualClock()
    sim = Simulator(MockConfig(), clock)
    req = request_for(text(64, seed=1))
    run_one(sim, clock, req)
    again = run_one(sim, clock, req)
    assert again.num_cached_tokens == 48  # at least one token is computed to produce logits


def test_prefix_cache_lru_eviction():
    clock = VirtualClock()
    sim = Simulator(MockConfig(kv_capacity_tokens=2048, max_model_len=2048), clock)
    first = request_for(text(1000, seed=1))
    run_one(sim, clock, first)
    # 128 blocks total. Blocks are freed tail-first, so the first prompt's leading
    # blocks are the last of it to go; three unrelated prompts evict all of it.
    for seed in (2, 3, 4):
        run_one(sim, clock, request_for(text(1000, seed=seed)))
    assert run_one(sim, clock, first).num_cached_tokens == 0


def test_preemption_under_kv_pressure():
    cfg = MockConfig(kv_capacity_tokens=1024, max_model_len=512, max_num_seqs=16)
    result = closed_loop(cfg, concurrency=8, n_requests=8, prompt=100, output=300)
    assert result.sim.stats.num_preemptions > 0
    assert sum(s.preemptions for s in result.seqs) == result.sim.stats.num_preemptions
    assert len(result.seqs) == 8
    assert all(s.num_output == 300 for s in result.seqs)
    assert result.sim.kv.used_blocks == 0


def test_kv_usage_tracks_running_blocks():
    cfg = MockConfig(kv_capacity_tokens=1600, max_model_len=800)
    clock = VirtualClock()
    sim = Simulator(cfg, clock)
    sim.add(SimRequest(prompt_tokens=400, output_tokens=10))
    plan = sim.schedule()
    assert sim.kv.usage == pytest.approx(25 / 100)
    clock.advance(plan.duration_s)
    sim.finish_step(plan)
    assert 0 < sim.kv.usage <= 1


def test_abort_frees_kv():
    sim = Simulator(MockConfig(), VirtualClock())
    seq = sim.add(SimRequest(prompt_tokens=100, output_tokens=10))
    plan = sim.schedule()
    sim.abort(seq)
    assert sim.finish_step(plan) == []
    assert sim.kv.used_blocks == 0
    assert not sim.has_work


def test_queue_time_histogram_and_counters():
    cfg = MockConfig(max_num_seqs=1)
    result = closed_loop(cfg, concurrency=4, n_requests=4, prompt=50, output=5)
    stats = result.sim.stats
    assert stats.queue_time.count == 4
    assert stats.queue_time.total > 0
    assert stats.prompt_tokens == 200
    assert stats.generation_tokens == 20
    assert stats.request_success == {"length": 4}


def test_deterministic():
    cfg = MockConfig(kv_capacity_tokens=1024, max_model_len=512, max_num_seqs=16)
    runs = [closed_loop(cfg, concurrency=8, n_requests=16, prompt=100, output=200) for _ in "ab"]
    timings = [
        [(s.seq_id, s.first_token_s, s.finished_s, s.preemptions) for s in r.seqs] for r in runs
    ]
    assert timings[0] == timings[1]
    assert runs[0].sim.stats == runs[1].sim.stats


def test_rejects_request_over_max_model_len():
    sim = Simulator(MockConfig(max_model_len=100), VirtualClock())
    with pytest.raises(ValueError):
        sim.add(SimRequest(prompt_tokens=90, output_tokens=11))


def test_config_requires_kv_for_one_sequence():
    with pytest.raises(ValueError):
        MockConfig(kv_capacity_tokens=1000, max_model_len=2000)


# ---------------------------------------------------------------- cache_salt (vLLM)


def salted(prompt: str, salt: str | None) -> SimRequest:
    pieces = TOK.pieces(prompt)
    return SimRequest(
        prompt_tokens=len(pieces),
        output_tokens=4,
        block_hashes=prompt_block_hashes(pieces, 16, salt),
    )


def test_cache_salt_keeps_prefix_caches_apart():
    """vLLM puts `cache_salt` into the first block's hash: the same prompt with another
    salt, or without one, finds nothing cached; with the same salt it does. (M4's C10
    direct path salts each repetition; a mock that ignored the salt served the direct
    path's prompts from the gateway path's cache, 2026-12-08.)"""
    prompt = text(300, seed=7)
    assert prompt_block_hashes(TOK.pieces(prompt), 16, None) == prompt_block_hashes(
        TOK.pieces(prompt), 16, ""
    )
    for first, second, hits in (
        (None, "a1", 0),
        ("a1", None, 0),
        ("a1", "b2", 0),
        ("a1", "a1", 288),
        (None, None, 288),
    ):
        clock = VirtualClock()
        sim = Simulator(MockConfig(), clock)
        run_one(sim, clock, salted(prompt, first))
        assert run_one(sim, clock, salted(prompt, second)).num_cached_tokens == hits, (
            first,
            second,
        )


# ---------------------------------------------------------------- first-token delay


SHAPE = MockConfig(
    step_base_ms=40,
    decode_ms_per_seq=0,
    prefill_ms_per_token=0,
    first_token_delay_ms=100,
    first_token_delay_ms_per_token=0.5,
    step_clock=True,
    max_num_seqs=64,
    kv_capacity_tokens=1 << 20,
)


def tick(sim: Simulator, clock: VirtualClock, until: float) -> list[tuple[float, SimSequence]]:
    """The engine's step clock without its event loop: steps of `step_base_ms` back to
    back from now (empty ones while requests wait out their delay); (step end, sequence)
    for each token sampled, until `until`."""
    out = []
    step = sim.config.step_base_ms / 1000
    while clock.now < until:
        plan = sim.schedule()
        clock.advance(step if plan is None else plan.duration_s)
        if plan is not None:
            out += [(clock.now, s) for s in sim.finish_step(plan)]
    return out


def test_first_token_comes_with_the_first_step_after_the_delay():
    """Admitted to the first step that starts at least 100 ms + 0.5 ms per prompt token
    after the arrival; the first token at that step's end; every running stream's token
    on the same step (one step for all), the step never lengthened by the prefill."""
    clock = VirtualClock()
    sim = Simulator(SHAPE, clock)
    a = sim.add(SimRequest(prompt_tokens=220, output_tokens=5))  # ready at 0.210
    clock.advance(0.010)
    b = sim.add(SimRequest(prompt_tokens=30, output_tokens=5))  # ready at 0.125
    assert sim.next_ready_s() == pytest.approx(0.125)
    assert sim.schedule() is None  # both still in their delay
    clock.now = 0.0  # the clock's steps start at 0, 40, 80, ... ms
    tokens = tick(sim, clock, 0.6)
    # b (ready 125 ms) is admitted to the step that starts at 160 and samples at 200: a
    # short prompt that arrived later goes before the long one at the queue's head; a
    # (ready 210) starts at 240 and samples at 280.
    assert b.first_scheduled_s == pytest.approx(0.160) and b.first_token_s == pytest.approx(0.200)
    assert a.first_scheduled_s == pytest.approx(0.240) and a.first_token_s == pytest.approx(0.280)
    times = sorted({round(t, 6) for t, _ in tokens})
    assert all(round(t / 0.040, 6).is_integer() for t in times)  # only on step ends
    assert a.finished_s == pytest.approx(0.280 + 4 * 0.040)


def test_first_token_delay_counts_only_uncached_prompt_tokens():
    clock = VirtualClock()
    sim = Simulator(SHAPE, clock)
    prompt = text(320, seed=3)
    first = sim.add(salted(prompt, None))
    tick(sim, clock, 1.0)
    assert first.first_scheduled_s - first.arrival_s == pytest.approx(0.100 + 0.5 * 0.320, abs=0.04)
    start = clock.now
    again = sim.add(salted(prompt, None))  # 304 of 320 tokens cached: 16 left
    assert sim.next_ready_s() == pytest.approx(start + 0.100 + 0.5 * 0.016)
    other = sim.add(salted(prompt, "s1"))  # salted: nothing cached
    assert sim.ready_s(other, 0) == pytest.approx(start + 0.100 + 0.5 * 0.320)
    tick(sim, clock, start + 1.0)
    assert again.num_cached_tokens == 304 and other.num_cached_tokens == 0


def test_no_delay_admits_as_before():
    """With the delay at 0 every waiting request is ready: the queue's head first, at the
    next step, as before (the other tests of this file run that way)."""
    clock = VirtualClock()
    sim = Simulator(MockConfig(), clock)
    seq = sim.add(SimRequest(prompt_tokens=10, output_tokens=2))
    assert sim.next_ready_s() == pytest.approx(0.0)
    plan = sim.schedule()
    assert plan is not None and plan.scheduled[0][0] is seq


def test_a_preempted_sequence_waits_no_second_delay():
    clock = VirtualClock()
    sim = Simulator(SHAPE, clock)
    seq = sim.add(SimRequest(prompt_tokens=100, output_tokens=5))
    assert sim.ready_s(seq, 0) == pytest.approx(0.150)
    seq.first_scheduled_s = 0.2  # scheduled once, then preempted (recompute)
    assert sim.ready_s(seq, 0) == pytest.approx(seq.arrival_s)
