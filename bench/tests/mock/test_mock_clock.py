"""The mock engine's step clock (`MockConfig.step_clock`, loom_bench.mock.engine): pure
functions, no event loop, no sleeps."""

from __future__ import annotations

import pytest

from loom_bench.mock.engine import ClockStats, next_step_end


def test_without_the_step_clock_a_step_lasts_its_duration_from_its_start():
    assert next_step_end(None, 10.0, 0.04, False) == (pytest.approx(10.04), False)
    assert next_step_end(9.9, 10.0, 0.04, False) == (pytest.approx(10.04), False)


def test_the_step_clock_keeps_its_cadence_through_a_late_start():
    """A step that begins up to one step late (the loop busy with the last step's chunks)
    ends one step after the previous end: the steps after it are not shifted."""
    assert next_step_end(None, 10.0, 0.04, True) == (pytest.approx(10.04), False)
    assert next_step_end(10.04, 10.04, 0.04, True) == (pytest.approx(10.08), False)
    assert next_step_end(10.04, 10.07, 0.04, True) == (pytest.approx(10.08), False)


def test_a_start_a_whole_step_late_restarts_the_clock_and_counts_a_slip():
    end, slipped = next_step_end(10.04, 10.09, 0.04, True)
    assert end == pytest.approx(10.13) and slipped


def test_clock_stats():
    stats = ClockStats()
    stats.observe(empty=True, late_s=None, slipped=False)
    stats.observe(empty=False, late_s=0.002, slipped=False)
    stats.observe(empty=False, late_s=0.050, slipped=True)
    assert stats.to_json() == {
        "steps": 3, "empty_steps": 1, "slips": 1, "late_max_ms": 50.0, "late_mean_ms": 26.0,
    }  # fmt: skip
    assert ClockStats().to_json()["late_mean_ms"] is None


def test_new_timing_fields_at_their_defaults_leave_the_config_hash_as_before():
    """A mock config's hash is a mock cell's identity: the first-token delay and the step
    clock are left out of the dump at their defaults (the pinned default hash in
    test_main.py holds), and in it when set."""
    from loom_bench.mock.config import MockConfig
    from loom_bench.provenance import config_hash

    new = {"first_token_delay_ms", "first_token_delay_ms_per_token", "step_clock"}
    assert not new & set(MockConfig().model_dump())
    shaped = MockConfig(step_clock=True, first_token_delay_ms=60.0)
    dump = shaped.model_dump()
    assert dump["step_clock"] is True and dump["first_token_delay_ms"] == 60.0
    assert "first_token_delay_ms_per_token" not in dump
    assert config_hash(shaped) != config_hash(MockConfig())
    assert MockConfig.model_validate(dump) == shaped
