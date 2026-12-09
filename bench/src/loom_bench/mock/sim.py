"""Simulated continuous-batching engine, modelled on the vLLM V1 scheduler.

Pure and synchronous: a driver calls `schedule()`, waits `plan.duration_s`
(real sleep or a `VirtualClock` advance), then calls `finish_step(plan)`.

Each sequence schedules `num_tokens - num_computed` tokens per step, capped by
the shared token budget, so prefill, chunked prefill, decode (one token) and
recompute after preemption are the same code path. A token is sampled when a
step brings `num_computed` up to `num_tokens`.
"""

from __future__ import annotations

import bisect
import hashlib
import random
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from loom_bench.mock.config import MockConfig

Clock = Callable[[], float]

# vLLM V1 request latency buckets (seconds).
QUEUE_TIME_BUCKETS = (
    0.3, 0.5, 0.8, 1.0, 1.5, 2.0, 2.5, 5.0, 10.0, 15.0, 20.0, 30.0, 40.0, 50.0, 60.0,
    120.0, 240.0, 480.0, 960.0, 1920.0, 7680.0,
)  # fmt: skip


class VirtualClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def prompt_block_hashes(
    pieces: Sequence[str], block_size: int, cache_salt: str | None = None
) -> tuple[bytes, ...]:
    """Chained hashes of the full blocks of a tokenized prompt (vLLM-style).

    Block i's hash covers all tokens up to the end of block i, so equal hashes
    mean equal prefixes. A `cache_salt` goes into the first block's hash, as vLLM puts the
    request's `cache_salt` into its first block's extra keys: through the chain every
    block differs, so requests with different salts (or one salted, one not) never share
    a cached block, and requests with the same salt share them as unsalted ones do.
    """
    hashes: list[bytes] = []
    prev = b""
    for start in range(0, len(pieces) - block_size + 1, block_size):
        h = hashlib.blake2b(prev, digest_size=16)
        if start == 0 and cache_salt:
            salt = cache_salt.encode()
            h.update(b"cache_salt")
            h.update(len(salt).to_bytes(4, "big"))
            h.update(salt)
        for piece in pieces[start : start + block_size]:
            data = piece.encode()
            h.update(len(data).to_bytes(4, "big"))
            h.update(data)
        prev = h.digest()
        hashes.append(prev)
    return tuple(hashes)


@dataclass(frozen=True, slots=True)
class SimRequest:
    prompt_tokens: int
    output_tokens: int
    block_hashes: tuple[bytes, ...] = ()
    finish_reason: str = "length"

    def __post_init__(self) -> None:
        if self.prompt_tokens < 1 or self.output_tokens < 1:
            raise ValueError("prompt_tokens and output_tokens must be >= 1")


class SeqStatus(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    FINISHED = "finished"
    ABORTED = "aborted"


@dataclass(eq=False, slots=True)
class SimSequence:
    seq_id: int
    request: SimRequest
    arrival_s: float
    status: SeqStatus = SeqStatus.WAITING
    num_computed: int = 0
    num_output: int = 0
    # Prefix-cache hit at first admission; what the API reports as cached tokens.
    num_cached_tokens: int | None = None
    first_scheduled_s: float | None = None
    first_token_s: float | None = None
    finished_s: float | None = None
    preemptions: int = 0
    # Output tokens the last step emitted (more than one under speculative decoding).
    num_new: int = 0
    # KV blocks held: shared content-addressed prompt blocks, then private ones.
    hashed_blocks: list[bytes] = field(default_factory=list)
    private_blocks: int = 0

    @property
    def num_tokens(self) -> int:
        return self.request.prompt_tokens + self.num_output

    @property
    def finished(self) -> bool:
        return self.status is SeqStatus.FINISHED

    @property
    def num_blocks(self) -> int:
        return len(self.hashed_blocks) + self.private_blocks


@dataclass(slots=True)
class Histogram:
    bounds: tuple[float, ...]
    counts: list[int] = field(init=False)  # per bucket, non-cumulative; last is +Inf
    total: float = 0.0
    count: int = 0

    def __post_init__(self) -> None:
        self.counts = [0] * (len(self.bounds) + 1)

    def observe(self, value: float) -> None:
        self.counts[bisect.bisect_left(self.bounds, value)] += 1
        self.total += value
        self.count += 1


@dataclass(slots=True)
class SimStats:
    num_preemptions: int = 0
    prefix_cache_queries: int = 0  # tokens looked up
    prefix_cache_hits: int = 0  # tokens found
    prompt_tokens: int = 0
    generation_tokens: int = 0
    request_success: dict[str, int] = field(default_factory=dict)  # by finish reason
    queue_time: Histogram = field(default_factory=lambda: Histogram(QUEUE_TIME_BUCKETS))
    # Speculative decoding, as vLLM V1 counts it: a draft is one sequence's non-empty
    # proposal in one step.
    spec_drafts: int = 0
    spec_draft_tokens: int = 0
    spec_accepted_tokens: int = 0
    spec_accepted_per_pos: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class StepPlan:
    scheduled: tuple[tuple[SimSequence, int], ...]  # (sequence, tokens computed this step)
    num_decode_seqs: int
    num_prefill_tokens: int
    duration_s: float
    # Draft tokens per scheduled entry (aligned with `scheduled`); empty when none.
    drafts: tuple[int, ...] = ()

    def draft_of(self, index: int) -> int:
        return self.drafts[index] if self.drafts else 0


class KVCache:
    """Block accounting with an LRU prefix cache.

    Hashed blocks with no running reference stay resident and reusable but
    count as free; allocation evicts them least-recently-freed first.
    """

    def __init__(self, num_blocks: int) -> None:
        self.num_blocks = num_blocks
        self._private = 0
        self._refs: dict[bytes, int] = {}
        self._evictable: OrderedDict[bytes, None] = OrderedDict()

    @property
    def used_blocks(self) -> int:
        return self._private + len(self._refs)

    @property
    def free_blocks(self) -> int:
        return self.num_blocks - self.used_blocks

    @property
    def usage(self) -> float:
        return self.used_blocks / self.num_blocks

    def num_hits(self, hashes: Sequence[bytes]) -> int:
        """Length of the leading run of `hashes` resident in the cache."""
        n = 0
        for h in hashes:
            if h not in self._refs and h not in self._evictable:
                break
            n += 1
        return n

    def can_allocate(self, num_private: int, acquire: Sequence[bytes] = ()) -> bool:
        revived = sum(1 for h in acquire if h not in self._refs)
        return num_private + revived <= self.free_blocks

    def allocate(self, seq: SimSequence, num_private: int, acquire: Sequence[bytes] = ()) -> None:
        for h in acquire:
            if h in self._refs:
                self._refs[h] += 1
            else:
                del self._evictable[h]
                self._refs[h] = 1
            seq.hashed_blocks.append(h)
        self._private += num_private
        seq.private_blocks += num_private
        self._evict_overflow()

    def promote(self, seq: SimSequence, h: bytes) -> None:
        """Turn one of `seq`'s private blocks into the cached block `h`."""
        self._private -= 1
        seq.private_blocks -= 1
        if h in self._refs:
            self._refs[h] += 1  # computed concurrently by another sequence; share it
        else:
            self._evictable.pop(h, None)
            self._refs[h] = 1
        seq.hashed_blocks.append(h)
        self._evict_overflow()

    def release(self, seq: SimSequence) -> None:
        self._private -= seq.private_blocks
        # Tail blocks first, so a request's deepest blocks are evicted before its prefix.
        for h in reversed(seq.hashed_blocks):
            self._refs[h] -= 1
            if self._refs[h] == 0:
                del self._refs[h]
                self._evictable[h] = None
        seq.hashed_blocks.clear()
        seq.private_blocks = 0

    def _evict_overflow(self) -> None:
        while self.used_blocks + len(self._evictable) > self.num_blocks:
            self._evictable.popitem(last=False)


class Simulator:
    def __init__(self, config: MockConfig, clock: Clock) -> None:
        self.config = config
        self.clock = clock
        self.kv = KVCache(config.num_kv_blocks)
        self.stats = SimStats(spec_accepted_per_pos=[0] * config.spec_tokens)
        self._rng = random.Random(config.seed)
        self._waiting: deque[SimSequence] = deque()
        self._running: list[SimSequence] = []
        self._next_id = 0

    @property
    def num_running(self) -> int:
        return len(self._running)

    @property
    def num_waiting(self) -> int:
        return len(self._waiting)

    @property
    def has_work(self) -> bool:
        return bool(self._running or self._waiting)

    def add(self, request: SimRequest) -> SimSequence:
        if request.prompt_tokens + request.output_tokens > self.config.max_model_len:
            raise ValueError("request exceeds max_model_len")
        seq = SimSequence(seq_id=self._next_id, request=request, arrival_s=self.clock())
        self._next_id += 1
        self._waiting.append(seq)
        return seq

    def abort(self, seq: SimSequence) -> None:
        if seq.status is SeqStatus.WAITING:
            self._waiting.remove(seq)
        elif seq.status is SeqStatus.RUNNING:
            self.kv.release(seq)
            self._running.remove(seq)
        else:
            return
        seq.status = SeqStatus.ABORTED

    def schedule(self) -> StepPlan | None:
        """Pick the work for the next step; None when idle."""
        budget = self.config.max_batched_tokens
        scheduled: list[tuple[SimSequence, int]] = []
        drafts: dict[int, int] = {}  # seq_id -> draft tokens this step
        preempted = False

        idx = 0
        while idx < len(self._running) and budget > 0:
            seq = self._running[idx]
            n = min(seq.num_tokens - seq.num_computed, budget)
            d = self._draft(seq, n, budget)
            n += d
            need = self._blocks_needed(seq, n)
            while not self.kv.can_allocate(need):
                victim = self._running.pop()
                self._preempt(victim)
                preempted = True
                if victim is seq:
                    break
            else:
                self.kv.allocate(seq, need)
                scheduled.append((seq, n))
                if d:
                    drafts[seq.seq_id] = d
                budget -= n
                idx += 1

        # Like vLLM, admit nothing new in a step that had to preempt.
        if not preempted:
            budget = self._admit(budget, scheduled)

        if not scheduled:
            return None
        num_decode = 0
        num_prefill = 0
        for seq, n in scheduled:
            if n - drafts.get(seq.seq_id, 0) == 1 and seq.num_computed >= seq.request.prompt_tokens:
                num_decode += 1
            else:
                num_prefill += n
        cfg = self.config
        num_drafted = sum(drafts.values())
        ms = (
            cfg.step_base_ms
            + cfg.decode_ms_per_seq * (num_decode + num_drafted)
            + cfg.prefill_ms_per_token * num_prefill
            + (cfg.spec_overhead_ms if num_drafted else 0.0)
        )
        return StepPlan(
            tuple(scheduled),
            num_decode,
            num_prefill,
            ms / 1000 * cfg.time_scale,
            tuple(drafts.get(seq.seq_id, 0) for seq, _ in scheduled) if drafts else (),
        )

    def _draft(self, seq: SimSequence, n: int, budget: int) -> int:
        """Draft tokens for `seq` this step: only a decode (one token to compute), never
        past the request's last output token, within the step's token budget."""
        cfg = self.config
        if cfg.spec_tokens == 0 or n != 1 or seq.num_computed < seq.request.prompt_tokens:
            return 0
        room = min(cfg.spec_tokens, seq.request.output_tokens - seq.num_output - 1, budget - 1)
        if room <= 0 or self._rng.random() >= cfg.spec_draft_rate:
            return 0
        return room

    def finish_step(self, plan: StepPlan) -> list[SimSequence]:
        """Apply a step's results; returns sequences that sampled a token."""
        now = self.clock()
        emitted: list[SimSequence] = []
        for i, (seq, n) in enumerate(plan.scheduled):
            if seq.status is not SeqStatus.RUNNING:
                continue  # aborted while the step ran
            d = plan.draft_of(i)
            accepted = self._verify(d)
            # Rejected drafts roll back: the KV keeps the computed token and the accepted.
            seq.num_computed += n - d + accepted
            self._cache_full_blocks(seq)
            if seq.num_computed < seq.num_tokens:
                continue  # chunked prefill not done yet
            seq.num_new = 1 + accepted
            seq.num_output += seq.num_new
            self.stats.generation_tokens += seq.num_new
            if seq.first_token_s is None:
                seq.first_token_s = now
                self.stats.prompt_tokens += seq.request.prompt_tokens
            if seq.num_output >= seq.request.output_tokens:
                self._finish(seq, now)
            emitted.append(seq)
        return emitted

    def _verify(self, drafted: int) -> int:
        """Accepted draft tokens: each accepted with `spec_acceptance` while every earlier
        one was; recorded under vLLM's counters."""
        if drafted == 0:
            return 0
        accepted = 0
        while accepted < drafted and self._rng.random() < self.config.spec_acceptance:
            accepted += 1
        stats = self.stats
        stats.spec_drafts += 1
        stats.spec_draft_tokens += drafted
        stats.spec_accepted_tokens += accepted
        for pos in range(accepted):
            stats.spec_accepted_per_pos[pos] += 1
        return accepted

    def _hits(self, seq: SimSequence) -> tuple[tuple[bytes, ...], int]:
        """`seq`'s block hashes and how many of its leading blocks the cache holds now."""
        bs = self.config.block_size
        hashes = seq.request.block_hashes if self.config.prefix_caching else ()
        # At least one token must be computed to produce logits.
        return hashes, min(self.kv.num_hits(hashes), (seq.num_tokens - 1) // bs)

    def ready_s(self, seq: SimSequence, hit_tokens: int) -> float:
        """When `seq` may be admitted: its arrival plus its first-token delay
        (`MockConfig.first_token_delay_ms` and `_per_token` over its uncached prompt
        tokens). A sequence already scheduled once (preempted, now recomputed) waits none."""
        cfg = self.config
        if seq.first_scheduled_s is not None:
            return seq.arrival_s
        uncached = max(0, seq.request.prompt_tokens - hit_tokens)
        ms = cfg.first_token_delay_ms + cfg.first_token_delay_ms_per_token * uncached
        return seq.arrival_s + ms / 1000 * cfg.time_scale

    def next_ready_s(self) -> float | None:
        """The earliest time a waiting sequence may be admitted (by the cache as it is
        now); None when none waits."""
        bs = self.config.block_size
        out: float | None = None
        for seq in self._waiting:
            _, hit_blocks = self._hits(seq)
            t = self.ready_s(seq, hit_blocks * bs)
            out = t if out is None else min(out, t)
        return out

    def _admit(self, budget: int, scheduled: list[tuple[SimSequence, int]]) -> int:
        """Admit waiting sequences in order, skipping those still in their first-token
        delay (`ready_s`), until the token budget, `max_num_seqs` or the KV cache stops
        it. Without a delay every waiting sequence is ready: the queue's head first."""
        bs = self.config.block_size
        now = self.clock()
        for seq in list(self._waiting):
            if budget <= 0 or len(self._running) >= self.config.max_num_seqs:
                break
            hashes, hit_blocks = self._hits(seq)
            hit_tokens = hit_blocks * bs
            if now < self.ready_s(seq, hit_tokens):
                continue
            n = min(seq.num_tokens - hit_tokens, budget)
            need = -(-(hit_tokens + n) // bs) - hit_blocks
            if not self.kv.can_allocate(need, hashes[:hit_blocks]):
                break
            self._waiting.remove(seq)
            self.kv.allocate(seq, need, hashes[:hit_blocks])
            seq.num_computed = hit_tokens
            seq.status = SeqStatus.RUNNING
            self._running.append(seq)
            if self.config.prefix_caching:
                self.stats.prefix_cache_queries += seq.num_tokens
                self.stats.prefix_cache_hits += hit_tokens
            if seq.first_scheduled_s is None:
                seq.first_scheduled_s = self.clock()
                seq.num_cached_tokens = hit_tokens
                self.stats.queue_time.observe(seq.first_scheduled_s - seq.arrival_s)
            scheduled.append((seq, n))
            budget -= n
        return budget

    def _blocks_needed(self, seq: SimSequence, n: int) -> int:
        bs = self.config.block_size
        return max(0, -(-(seq.num_computed + n) // bs) - seq.num_blocks)

    def _cache_full_blocks(self, seq: SimSequence) -> None:
        if not self.config.prefix_caching:
            return
        hashes = seq.request.block_hashes
        full = min(seq.num_computed // self.config.block_size, len(hashes))
        for i in range(len(seq.hashed_blocks), full):
            self.kv.promote(seq, hashes[i])

    def _preempt(self, seq: SimSequence) -> None:
        # Recompute-style: drop the KV, keep generated tokens, rejoin at the queue head.
        self.kv.release(seq)
        seq.num_computed = 0
        seq.status = SeqStatus.WAITING
        seq.preemptions += 1
        self.stats.num_preemptions += 1
        self._waiting.appendleft(seq)

    def _finish(self, seq: SimSequence, now: float) -> None:
        seq.status = SeqStatus.FINISHED
        seq.finished_s = now
        self.kv.release(seq)
        self._running.remove(seq)
        reason = seq.request.finish_reason
        self.stats.request_success[reason] = self.stats.request_success.get(reason, 0) + 1
