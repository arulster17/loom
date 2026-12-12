"""Config hashes of two existing RunPod specs, pinned: what the bench records about a
pod (the create answer, the terminate answer) and how it handles a pod's placement
(docs/runpod-v2-migration-spec.md §9 step 7) are not part of a cell's identity, so they
must not move a cell's hash. `runpod-smoke-fp8` is the FP8 smoke M4 runs on its release;
`llama-3.3-70b-h100-tp2-runpod` is a pinned-hardware 70B spec. A change that means to move
a hash updates this pin on purpose and says why: stored runs are matched to their cells by
these hashes."""

import pytest

from loom_bench.experiment import EXPERIMENTS_DIR, expand, load_experiment
from loom_bench.registry import load_registry

# Read from `main` at de812b5 (2026-12-10), before this change.
PINNED: dict[str, dict[str, str]] = {
    "runpod-smoke-fp8.yaml": {
        "vllm": "7a203a3ffaccb1820fd23e6da9fab1d00c4cb51c427ce1572c56b08a8036107a",
        "vllm-fp8": "ca01dee38d78f73b9491c94023ffb6b076634fae1d290ad17151d3ce4788d4a6",
    },
    "llama-3.3-70b-h100-tp2-runpod.yaml": {
        "vllm-tp2": "2f7fb3f9372ba09550198b14978459e35c68866db852f44d4856c293a5adf8f9",
        "vllm-tp2-fp8": "0381825d763025fdf1752037fbd925abe0a992e191215227ccb01e48039e5afd",
    },
}


@pytest.mark.parametrize("spec", sorted(PINNED))
def test_runpod_config_hashes_stay_pinned(spec: str) -> None:
    cells = expand(load_experiment(EXPERIMENTS_DIR / spec), load_registry())
    assert {c.key: c.config_hash for c in cells} == PINNED[spec]
