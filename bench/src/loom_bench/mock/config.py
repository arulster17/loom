"""Mock backend configuration.

Defaults roughly match an 8B model on one 48 GB GPU, so unscaled runs give
plausible absolute numbers; benchmarks of the Lab itself only rely on shapes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

Probability = Annotated[float, Field(ge=0, le=1)]

# Fields added after mock cells were recorded, left out of a config's dump (and so of its
# `config_hash`, a mock cell's identity) while at these defaults: no recorded hash moves.
_UNHASHED_DEFAULTS: dict[str, Any] = {
    "first_token_delay_ms": 0.0,
    "first_token_delay_ms_per_token": 0.0,
    "step_clock": False,
}

# The fields a running server's timing can be changed to (`POST /mock/timing`): the step
# cost model, the first-token delay and the step clock. Nothing else changes at run time.
TIMING_FIELDS = (
    "step_base_ms",
    "decode_ms_per_seq",
    "prefill_ms_per_token",
    "first_token_delay_ms",
    "first_token_delay_ms_per_token",
    "step_clock",
)


class MockConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_serializer(mode="wrap")
    def _drop_unhashed_defaults(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> Any:
        out = handler(self)
        if isinstance(out, dict):
            for key, default in _UNHASHED_DEFAULTS.items():
                if key in out and out[key] == default:
                    out.pop(key)
        return out

    models: list[str] = Field(default_factory=lambda: ["mock-model"], min_length=1)
    max_model_len: PositiveInt = 32768

    # Scheduler / KV cache (vLLM V1 semantics: the token budget covers decode tokens too).
    max_num_seqs: PositiveInt = 256
    max_batched_tokens: PositiveInt = 8192
    kv_capacity_tokens: PositiveInt = 196_608
    block_size: PositiveInt = 16
    prefix_caching: bool = True

    # Step cost model, in simulated milliseconds.
    step_base_ms: NonNegativeFloat = 6.0
    decode_ms_per_seq: NonNegativeFloat = 0.15
    prefill_ms_per_token: NonNegativeFloat = 0.06
    # A request's first-token delay: the scheduler admits it no earlier than this long
    # after its arrival, plus `first_token_delay_ms_per_token` per prompt token it does not
    # find in the prefix cache. Its first token then comes at the end of the first step
    # that starts after the delay, with every other running sequence's token of that step.
    # It stands for the queueing and chunked prefill a request waits through under load,
    # without lengthening the other sequences' steps (set `prefill_ms_per_token` to 0 for
    # that). 0 and 0: admitted at the next step, as before.
    first_token_delay_ms: NonNegativeFloat = 0.0
    first_token_delay_ms_per_token: NonNegativeFloat = 0.0
    # A fixed step clock: each step ends one step's duration after the previous step's end,
    # so a step that starts late (the event loop busy sending the last step's chunks) by
    # less than its duration does not shift the steps after it; a later start restarts the
    # clock and counts as a slip (`AsyncEngine.clock_stats`). While a request waits out its
    # first-token delay with nothing running, the clock ticks empty steps of `step_base_ms`.
    # False: each step sleeps its duration after the previous one's work, as before.
    step_clock: bool = False

    # Speculative decoding (off at 0 draft tokens). Each decode step a running sequence
    # drafts `spec_tokens` tokens (with probability `spec_draft_rate`, below 1 for an
    # n-gram lookup that finds no match), the step verifies them at `decode_ms_per_seq`
    # per drafted token on top of the sequence's own, and drafting adds
    # `spec_overhead_ms` to a step that drafted anything. A draft token is accepted with
    # probability `spec_acceptance` when every earlier one was, and the step emits the
    # accepted tokens plus one (the target's own). So at a small batch, where the fixed
    # step cost dominates, a step yields more tokens for about the same time; at a large
    # batch the extra verify work grows with every sequence and the gain fades.
    spec_tokens: NonNegativeInt = 0
    spec_acceptance: Probability = 0.7
    spec_draft_rate: Probability = 1.0
    spec_overhead_ms: NonNegativeFloat = 0.0
    # Real seconds per simulated second; applies to every simulated wait (steps, startup).
    time_scale: PositiveFloat = 1.0

    seed: int = 0
    # Free-text answers have an exponentially distributed natural length with this mean.
    mean_output_tokens: PositiveInt = 200

    # Quality knobs: share of prompts answered wrongly / with broken JSON, and logit noise.
    degrade: Probability = 0.0
    logprob_noise: NonNegativeFloat = 0.0
    # Logit noise drawn afresh for every request, like a batch-variant engine whose
    # numerics depend on what shares the batch: scoring the same text twice differs a
    # little, which gives the divergence noise floor something to measure.
    logprob_jitter: NonNegativeFloat = 0.0
    # False reports every completions `text_offset` as -1, as SGLang does.
    text_offsets: bool = True
    # Imitate a byte-level BPE tokenizer (mock/bytelevel.py): free text mixes in multi-byte
    # characters split across two tokens, and non-streaming completions logprobs render
    # them as vLLM does ("" then the whole character) with text_offsets on, or as SGLang
    # does (each token alone, a fragment as latin-1 bytes) with it off.
    byte_level: bool = False
    # False rejects `logprobs` on /v1/completions with a 400 ("logprobs is not supported"),
    # as an engine without prompt logprobs would: the divergence check cannot score it.
    completions_logprobs: bool = True

    # Where /start_profile ... /stop_profile writes its synthetic trace
    # (loom_bench.profile.mock_trace); None: the endpoints answer 404, as vLLM does
    # without --profiler-config.
    profile_dir: str | None = None

    # Faults.
    error_rate: Probability = 0.0
    abort_rate: Probability = 0.0
    startup_delay_s: NonNegativeFloat = 0.0

    @model_validator(mode="after")
    def _one_sequence_fits(self) -> Self:
        if self.num_kv_blocks < -(-self.max_model_len // self.block_size):
            raise ValueError("kv_capacity_tokens must hold at least one max_model_len sequence")
        return self

    @property
    def num_kv_blocks(self) -> int:
        return self.kv_capacity_tokens // self.block_size

    @classmethod
    def from_yaml(cls, path: str | Path) -> MockConfig:
        data = yaml.safe_load(Path(path).read_text()) or {}
        return cls.model_validate(data)
