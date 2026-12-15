"""Stage timing utilities for pipeline latency instrumentation."""

from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from time import perf_counter


@dataclass
class StageTiming:
    """Elapsed wall-clock time recorded for a single pipeline stage."""

    stage: str
    elapsed_ms: float = 0.0


@contextmanager
def stage_timer(
    stage: str,
    timings: MutableMapping[str, float] | None = None,
    *,
    accumulate: bool = True,
) -> Iterator[StageTiming]:
    """Measure a block's elapsed milliseconds using a monotonic clock.

    If ``timings`` is provided, stores ``elapsed_ms`` under ``stage`` even when
    an exception is raised inside the context.
    """
    result = StageTiming(stage=stage)
    start = perf_counter()
    try:
        yield result
    finally:
        elapsed_ms = (perf_counter() - start) * 1000.0
        result.elapsed_ms = round(elapsed_ms, 3)
        if timings is not None:
            previous = timings.get(stage, 0.0) if accumulate else 0.0
            timings[stage] = round(previous + elapsed_ms, 3)
