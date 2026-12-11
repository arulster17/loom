"""Config hashes of two existing specs, pinned: the cells' identity (model, engine
launch and hardware, `experiment.build_cell`) must not move when the bench changes only
what it records about a run (the GPU record of 2026-12-10, `metrics/gpu.py` and
`run_job.sh`). A change that means to move a hash updates this pin on purpose and says
why; stored runs are matched to their cells by these hashes."""

import pytest

from loom_bench.experiment import EXPERIMENTS_DIR, expand, load_experiment
from loom_bench.registry import load_registry

# Read from `main` at de812b5 (2026-12-10), before the GPU record.
PINNED = {
    "runpod-smoke.yaml": {
        "vllm": "7a203a3ffaccb1820fd23e6da9fab1d00c4cb51c427ce1572c56b08a8036107a",
        "sglang": "67df38a32da2c3963020756df69ca25e6244c4099ee6ce4fce59bc954eaadbc0",
    },
    "qwen3-8b-winner-ada-runpod.yaml": {
        "winner-l40": "79f3ed55103214d7952c3ccd5ddac7487740dd95ca96d865a62b9e39658b607a",
        "winner-rtx6000ada": "923d0f675d7b6ad82ce962c7f7634340ba5bccff39420da85cfa75659620e77a",
    },
}


@pytest.mark.parametrize("spec", sorted(PINNED))
def test_config_hashes_stay_pinned(spec: str) -> None:
    cells = expand(load_experiment(EXPERIMENTS_DIR / spec), load_registry())
    assert {c.key: c.config_hash for c in cells} == PINNED[spec]
