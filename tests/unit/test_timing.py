"""Unit tests for the stage_timer context manager."""

import time

import pytest

from filing_analyst.timing import stage_timer


@pytest.mark.unit
def test_stage_timer_records_and_accumulates_ms() -> None:
    timings: dict[str, float] = {}

    with stage_timer("retrieve", timings) as first:
        time.sleep(0.01)

    assert first.stage == "retrieve"
    assert first.elapsed_ms > 0.0
    assert timings["retrieve"] == pytest.approx(first.elapsed_ms, abs=0.01)

    with stage_timer("retrieve", timings) as second:
        time.sleep(0.01)

    assert timings["retrieve"] == pytest.approx(first.elapsed_ms + second.elapsed_ms, abs=0.02)


@pytest.mark.unit
def test_stage_timer_records_when_exception_raised() -> None:
    timings: dict[str, float] = {}

    with pytest.raises(RuntimeError, match="boom"), stage_timer("parse", timings):
        raise RuntimeError("boom")

    assert "parse" in timings
    assert timings["parse"] >= 0.0
