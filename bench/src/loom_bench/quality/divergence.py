"""Teacher-forced logprob divergence of a candidate endpoint from a reference.

Method:

1. The reference (normally the BF16 config) greedily continues each pinned
   prompt once, `max_new_tokens` tokens.
2. Both endpoints score the same text, prompt + continuation, through
   `/v1/completions` with ``echo: true, logprobs: k, max_tokens: 1``. Echo
   returns, for every prompt token, the top-k next-token distribution at that
   position, so both servers are conditioned on identical text (teacher
   forcing) and differences come from the weights / kernels alone.
3. For every continuation position we compare the two top-k lists:
   top-1 agreement (same argmax token) and an approximate KL(ref || cand).
4. Per prompt we average over its positions; the reported numbers are the
   mean over prompts with a percentile-bootstrap CI that resamples prompts
   (positions within a prompt are correlated, prompts are not).

The reference side of steps 1-2 (`capture_reference`) and the candidate side
of steps 2-4 (`score_against_reference`) are separate calls, so the two
engines never need to be up at once: the capture (`ReferenceLogprobs`) is
plain JSON, stored with the experiment and scored against each candidate
when its engine is up.

KL approximation (servers only return the top-k): over U = union of both
top-k token sets plus one "other" bucket. For each distribution, tokens of U
missing from its own top-k get an equal share of its unlisted mass
(1 - sum of listed probabilities), capped at its smallest listed probability
since they ranked below it; what is left of the unlisted mass goes to "other".
Both vectors are floored at 1e-10 and renormalised before computing
sum P log(P / Q). With identical top-k lists this is exact on the coarsened
distribution (a lower bound of the true KL by the data-processing
inequality); when the lists differ the imputed masses make it an estimate,
which grows sharply when one side's confident token is missing from the
other's list - the case that matters.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any

import numpy as np
import yaml
from pydantic import BaseModel, ConfigDict, Field

from loom_bench.detokenize import MAX_CONTEXT, REPLACEMENT, incremental_text
from loom_bench.quality.client import EvalClient
from loom_bench.stats import Interval, bootstrap_ci

EPS = 1e-10


def _filled(dist: Mapping[str, float], union: Sequence[str]) -> list[float]:
    probs = {t: math.exp(lp) for t, lp in dist.items()}
    listed = sum(probs.values())
    missing = [t for t in union if t not in probs]
    if missing:
        unlisted = max(0.0, 1.0 - listed)
        share = min(unlisted / (len(missing) + 1), min(probs.values(), default=unlisted))
        for t in missing:
            probs[t] = share
    other = max(0.0, 1.0 - sum(probs.values()))
    vec = np.array([probs[t] for t in union] + [other])
    vec = np.maximum(vec, EPS)
    return list(vec / vec.sum())


def approx_kl(ref: Mapping[str, float], cand: Mapping[str, float]) -> float:
    """Approximate KL(ref || cand) in nats from two top-k {token: logprob} maps."""
    if not ref or not cand:
        raise ValueError("both distributions need at least one listed token")
    union = sorted(set(ref) | set(cand))
    p = np.array(_filled(ref, union))
    q = np.array(_filled(cand, union))
    return max(0.0, float(np.sum(p * np.log(p / q))))


def top1(dist: Mapping[str, float]) -> str:
    """Highest-logprob token; ties go to the lexicographically smallest token."""
    return min(dist.items(), key=lambda kv: (-kv[1], kv[0]))[0]


@dataclass(frozen=True, slots=True)
class Position:
    token: str
    top: dict[str, float]


# --- per-token servers -------------------------------------------------------------
#
# SGLang's completions endpoint reports every `text_offset` as -1 ("not supported yet")
# and renders each token on its own (`detokenize.per_token_text`), so a character split
# across byte-level tokens comes back as raw-byte fragments where vLLM, the reference,
# renders "" and then the whole character (`detokenize.incremental_text`). To compare
# the two position by position, a per-token response is brought to vLLM's form: its
# tokens are matched against the scored text's UTF-8 bytes (which fixes every token's
# bytes exactly), re-rendered with vLLM's rule, and the offsets rebuilt as vLLM computes
# them (cumulative lengths of those strings). A token sequence that does not spell the
# text is rejected, so `compare_positions` still sees a real tokenizer mismatch.
#
# Top-k keys carry no ids either. A key's bytes are those of the echoed token when it
# is that token; otherwise its UTF-8 bytes, or its latin-1 bytes when it is a fragment
# (SGLang uses latin-1 only for bytes that are not valid UTF-8). Both readings fit only a
# key of latin-1 letters, and SGLang's form itself cannot tell those apart ("é" is a
# letter and also the lone byte 0xE9). Such a key reads as a fragment when it holds a C1
# control (never decoded text), finishes the character the previous tokens left
# unfinished, ends in an unfinished character of two or more bytes, or is a lone lead
# byte of a 3- or 4-byte character after text in such characters (CJK, symbols); as the
# letters it shows otherwise. A key with U+FFFD (a lossy fragment) has unknown bytes and
# joins vLLM's "" bucket. Keys that collide in vLLM's form keep the last value written,
# as in vLLM's own dict (SGLang lists the top-k by rank, as vLLM writes them). The
# guesswork only touches low-ranked alternatives: the echoed token's key is exact.

_C1_CONTROL = re.compile("[\x80-\x9f]")
# A per-token string with U+FFFD stands for at most this many bytes per character.
_MAX_FRAGMENT_BYTES = 4


def _readings(token: str) -> list[bytes]:
    """The raw bytes a per-token string can stand for, likeliest first."""
    out = [] if REPLACEMENT in token else [token.encode("utf-8")]
    try:
        raw = token.encode("latin-1")
    except UnicodeEncodeError:
        return out
    if raw in out:
        return out
    try:
        raw.decode("utf-8")
        return out  # valid UTF-8 is never rendered as latin-1
    except UnicodeDecodeError:
        pass
    if _C1_CONTROL.search(token):
        out.insert(0, raw)
    else:
        out.append(raw)
    return out


def _incomplete_tail(raw: bytes) -> int:
    """Length of an unfinished UTF-8 character ending `raw` (0 if none, or if `raw` is
    invalid before it)."""
    for cut in (1, 2, 3):
        head, tail = raw[:-cut], raw[-cut:]
        if len(tail) < cut:
            return 0
        lead = tail[0]
        need = 2 if 0xC2 <= lead <= 0xDF else 3 if 0xE0 <= lead <= 0xEF else 4
        if not 0xC2 <= lead <= 0xF4 or cut >= need:
            continue
        if any(not 0x80 <= b <= 0xBF for b in tail[1:]):
            return 0
        try:
            head.decode("utf-8")
        except UnicodeDecodeError:
            return 0
        return cut
    return 0


def _token_bytes(tokens: Sequence[str], tops: Sequence[Any], data: bytes) -> list[bytes]:
    """Each echoed token's raw bytes, all but a final generated token together spelling
    `data` exactly. A leading special token with no logprobs (BOS) may stand outside it."""
    n = len(tokens)

    def options(i: int, pos: int) -> list[bytes]:
        tok = tokens[i]
        opts = [r for r in _readings(tok) if data.startswith(r, pos) and (r or not tok)]
        if REPLACEMENT in tok:
            for size in range(1, _MAX_FRAGMENT_BYTES * tok.count(REPLACEMENT) + len(tok) + 1):
                piece = data[pos : pos + size]
                if len(piece) < size:
                    break
                if piece.decode("utf-8", "replace") == tok and piece not in opts:
                    opts.append(piece)
        if i == 0 and not tops[0] and not opts:
            opts.append(b"")
        return opts

    chosen: list[bytes] = []
    cursor = [0]
    pending = [iter(options(0, 0))] if n else []
    failed: set[tuple[int, int]] = set()
    while pending:
        i, pos = len(chosen), cursor[-1]
        if pos == len(data) and n - i <= 1:
            return chosen
        nxt = next(pending[-1], None)
        if nxt is None:
            failed.add((i, pos))
            pending.pop()
            if chosen:
                chosen.pop()
                cursor.pop()
            continue
        j, after = i + 1, pos + len(nxt)
        if (j, after) in failed:
            continue
        chosen.append(nxt)
        cursor.append(after)
        if after == len(data) and n - j <= 1:
            return chosen
        if j == n or after > len(data):
            failed.add((j, after))
            chosen.pop()
            cursor.pop()
            continue
        pending.append(iter(options(j, after)))
    raise ValueError(
        "server returned no text_offset and its echoed tokens do not spell the scored text"
    )


def _key_bytes(key: str, context: Sequence[bytes]) -> bytes | None:
    readings = _readings(key)
    if len(readings) < 2:
        return readings[0] if readings else None
    first, second = readings
    if _C1_CONTROL.search(key):
        return first  # the fragment reading, put first by `_readings`
    fragment = second
    before = b"".join(context[-MAX_CONTEXT:]).decode("utf-8", "replace")
    if before.endswith(REPLACEMENT) and incremental_text(fragment, context):
        return fragment  # it finishes the character the previous tokens left unfinished
    tail = _incomplete_tail(fragment)
    if tail >= 2:
        return fragment
    # A lone lead byte of a 3- or 4-byte character ("è" is also 0xE8, which starts many
    # CJK characters): a fragment in text of such characters, a letter elsewhere.
    last = before.rstrip()[-1:]
    if tail == 1 and fragment[-1] >= 0xE0 and last and ord(last) >= 0x800:
        return fragment
    return first


def incremental_logprobs(
    tokens: Sequence[str], tops: Sequence[Mapping[str, float] | None], text: str
) -> tuple[list[str], list[dict[str, float] | None], list[int]]:
    """A per-token completions response in vLLM's form: (tokens, top_logprobs,
    text_offset) as vLLM would have reported them for the same token ids."""
    data = text.encode("utf-8")
    spans = _token_bytes(tokens, tops, data)
    out_tokens: list[str] = []
    out_tops: list[dict[str, float] | None] = []
    for i, (tok, top) in enumerate(zip(tokens, tops, strict=True)):
        context = spans[:i]
        if i < len(spans):
            own = spans[i]
            rendered = incremental_text(own, context) if own or not tok else ""
        else:  # the generated token, past the scored text
            own, rendered = None, tok
        out_tokens.append(rendered)
        if not top:
            out_tops.append(None if top is None else {})
            continue
        converted: dict[str, float] = {}
        for key, lp in top.items():
            if own is not None and key == tok:
                converted[rendered] = lp
                continue
            raw = _key_bytes(key, context)
            converted["" if raw is None else incremental_text(raw, context)] = lp
        out_tops.append(converted)
    offsets, pos = [], 0
    for rendered in out_tokens:
        offsets.append(pos)
        pos += len(rendered)
    return out_tokens, out_tops, offsets


def scored_positions(
    logprobs: Mapping[str, Any], start: int, end: int, *, text: str | None = None
) -> list[Position]:
    """Echoed positions whose token starts in text[start:end].

    `logprobs` is a completions `choices[0].logprobs` object (tokens,
    top_logprobs, text_offset). The final generated token sits at offset
    `end` and is excluded. `text` is the scored text, needed for a server that
    reports no offsets (`incremental_logprobs`).
    """
    tokens, tops, raw = logprobs["tokens"], logprobs["top_logprobs"], logprobs["text_offset"]
    if not (len(tokens) == len(tops) == len(raw)):
        raise ValueError("logprobs arrays differ in length")
    if all(o >= 0 for o in raw):
        offsets = list(raw)
        bos = bool(tokens) and bool(tokens[0]) and not tops[0]
        if bos and text is not None and not text.startswith(tokens[0]):
            # A leading special token (BOS) the server counted into its offsets although
            # it is not part of the text: offsets shift back by its length.
            shift = len(tokens[0])
            offsets = [-1] + [o - shift for o in offsets[1:]]
    elif any(o >= 0 for o in raw):
        raise ValueError("text_offset mixes known and unknown (-1) offsets")
    elif text is None:
        raise ValueError("server returned no text_offset; scoring needs the scored text")
    else:
        tokens, tops, offsets = incremental_logprobs(tokens, tops, text)
    out = []
    for token, top, offset in zip(tokens, tops, offsets, strict=True):
        if start <= offset < end:
            if not top:
                raise ValueError("position without top_logprobs")
            out.append(Position(token, dict(top)))
    return out


@dataclass(frozen=True, slots=True)
class PromptDivergence:
    kl: list[float]
    agree: list[bool]

    @property
    def mean_kl(self) -> float:
        return float(np.mean(self.kl))

    @property
    def top1_rate(self) -> float:
        return float(np.mean(self.agree))


def compare_positions(ref: Sequence[Position], cand: Sequence[Position]) -> PromptDivergence:
    if [p.token for p in ref] != [p.token for p in cand]:
        raise ValueError(
            "reference and candidate tokenized the same text differently "
            f"({len(ref)} vs {len(cand)} positions); "
            "divergence needs the same tokenizer on both sides"
        )
    if not ref:
        raise ValueError("no positions to compare")
    return PromptDivergence(
        kl=[approx_kl(r.top, c.top) for r, c in zip(ref, cand, strict=True)],
        agree=[top1(r.top) == top1(c.top) for r, c in zip(ref, cand, strict=True)],
    )


class DivergenceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    n_prompts: int
    n_positions: int
    n_skipped: int  # prompts where the reference produced no continuation
    top_k: int
    kl: Interval  # mean over prompts of per-prompt mean KL(ref || cand), nats
    top1: Interval  # mean over prompts of per-prompt top-1 agreement rate


def aggregate(
    prompts: Sequence[PromptDivergence],
    *,
    top_k: int,
    n_skipped: int = 0,
    confidence: float = 0.95,
    n_boot: int = 10_000,
    seed: int = 0,
) -> DivergenceResult:
    if not prompts:
        raise ValueError("no prompts to aggregate")
    return DivergenceResult(
        n_prompts=len(prompts),
        n_positions=sum(len(p.kl) for p in prompts),
        n_skipped=n_skipped,
        top_k=top_k,
        kl=bootstrap_ci(
            [p.mean_kl for p in prompts], confidence=confidence, n_boot=n_boot, seed=seed
        ),
        top1=bootstrap_ci(
            [p.top1_rate for p in prompts], confidence=confidence, n_boot=n_boot, seed=seed
        ),
    )


def load_prompts() -> list[str]:
    """The pinned divergence prompt set shipped with the package."""
    text = resources.files("loom_bench.quality") / "data" / "divergence_prompts.yaml"
    data = yaml.safe_load(text.read_text(encoding="utf-8"))
    return [str(p) for p in data["prompts"]]


async def _score(client: EvalClient, text: str, top_k: int) -> Mapping[str, Any]:
    res = await client.complete(text, max_tokens=1, echo=True, logprobs=top_k)
    if res.logprobs is None:
        raise ValueError("server returned no logprobs for an echo request")
    return res.logprobs


class ReferencePosition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    token: str
    top: dict[str, float]  # top-k {token: logprob} at this position


class ReferencePrompt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt: str
    continuation: str  # empty when the reference produced none; the prompt is then skipped
    positions: list[ReferencePosition]


class ReferenceLogprobs(BaseModel):
    """Steps 1-2 for the reference side: its greedy continuations and its teacher-forced
    top-k logprobs over them. Captured once while the reference engine is up, stored as a
    JSON artifact, and scored against each candidate later (`score_against_reference`),
    so the two engines never need to run at the same time.

    `config_hash` and `provenance` identify the reference config; the runner fills them in
    when it stores the capture. `self_divergence` is the reference engine scored against
    this capture a second time under different batching (an eval job's
    `capture_and_floor`): its numerical noise floor, which the gate reports with each
    decision (it never sets a limit). None when it was not measured.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str  # served model name the reference answered as
    top_k: int
    max_new_tokens: int
    prompts: list[ReferencePrompt]
    config_hash: str | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)
    self_divergence: DivergenceResult | None = None


async def capture_reference(
    reference: EvalClient,
    prompts: Sequence[str],
    *,
    top_k: int = 5,
    max_new_tokens: int = 64,
) -> ReferenceLogprobs:
    """Greedy continuations and teacher-forced top-k logprobs from the reference endpoint.

    All continuations are generated first, then all scored, so the scoring requests are
    batched together as a candidate's are (up to the client's concurrency).
    """

    async def continuation(prompt: str) -> str:
        return (await reference.complete(prompt, max_tokens=max_new_tokens)).text

    async def scored(prompt: str, cont: str) -> ReferencePrompt:
        if not cont:
            return ReferencePrompt(prompt=prompt, continuation="", positions=[])
        text = prompt + cont
        logprobs = await _score(reference, text, top_k)
        positions = scored_positions(logprobs, len(prompt), len(text), text=text)
        return ReferencePrompt(
            prompt=prompt,
            continuation=cont,
            positions=[ReferencePosition(token=p.token, top=p.top) for p in positions],
        )

    conts = await asyncio.gather(*(continuation(p) for p in prompts))
    captured = await asyncio.gather(*(scored(p, c) for p, c in zip(prompts, conts, strict=True)))
    return ReferenceLogprobs(
        model=reference.model, top_k=top_k, max_new_tokens=max_new_tokens, prompts=captured
    )


async def score_against_reference(
    candidate: EvalClient,
    reference: ReferenceLogprobs,
    *,
    confidence: float = 0.95,
    n_boot: int = 10_000,
    seed: int = 0,
) -> DivergenceResult:
    """Steps 2-4 for the candidate: score the reference's texts and compare position by
    position with the captured reference logprobs."""

    async def one(p: ReferencePrompt) -> PromptDivergence | None:
        if not p.continuation:
            return None
        text = p.prompt + p.continuation
        logprobs = await _score(candidate, text, reference.top_k)
        ref = [Position(x.token, dict(x.top)) for x in p.positions]
        cand = scored_positions(logprobs, len(p.prompt), len(text), text=text)
        return compare_positions(ref, cand)

    results = await asyncio.gather(*(one(p) for p in reference.prompts))
    kept = [r for r in results if r is not None]
    return aggregate(
        kept,
        top_k=reference.top_k,
        n_skipped=len(results) - len(kept),
        confidence=confidence,
        n_boot=n_boot,
        seed=seed,
    )


async def measure_divergence(
    reference: EvalClient,
    candidate: EvalClient,
    prompts: Sequence[str],
    *,
    top_k: int = 5,
    max_new_tokens: int = 64,
    confidence: float = 0.95,
    n_boot: int = 10_000,
    seed: int = 0,
) -> DivergenceResult:
    """Both endpoints up at once: capture the reference, then score the candidate."""
    ref = await capture_reference(reference, prompts, top_k=top_k, max_new_tokens=max_new_tokens)
    return await score_against_reference(
        candidate, ref, confidence=confidence, n_boot=n_boot, seed=seed
    )
