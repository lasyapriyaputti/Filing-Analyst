"""Thread-safe rate limiting and circuit breaker utilities for HTTP clients."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from enum import StrEnum

SEC_MAX_RPS = 8.0


class CircuitState(StrEnum):
    """Lifecycle states of a circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(RuntimeError):
    """Raised when a request is rejected because the circuit breaker is open."""

    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = max(0.0, retry_after_seconds)
        super().__init__(f"Circuit breaker is open; retry after {self.retry_after_seconds:.2f}s")


class RateLimiter:
    """Thread-safe minimum-spacing rate limiter capped at SEC's 8 req/s limit."""

    def __init__(
        self,
        max_rps: float = SEC_MAX_RPS,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_rps <= 0.0 or max_rps > SEC_MAX_RPS:
            raise ValueError(f"max_rps must be in (0, {SEC_MAX_RPS}], got {max_rps}")
        self._max_rps = max_rps
        self._min_interval = 1.0 / max_rps
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_granted_at: float | None = None

    @property
    def max_rps(self) -> float:
        """Configured maximum requests per second."""
        return self._max_rps

    @property
    def min_interval_seconds(self) -> float:
        """Minimum required elapsed time between consecutive request grants."""
        return self._min_interval

    def acquire(self) -> float:
        """Block until the next request slot is available and return its timestamp."""
        with self._lock:
            now = self._clock()
            if self._last_granted_at is not None:
                while True:
                    elapsed = now - self._last_granted_at
                    remaining = self._min_interval - elapsed
                    if remaining <= 0.0:
                        break
                    self._sleep(remaining)
                    new_now = self._clock()
                    if new_now <= now:
                        # Avoid spinning if a custom test clock did not advance.
                        now = new_now
                        break
                    now = new_now
            self._last_granted_at = now
            return now


class CircuitBreaker:
    """Thread-safe circuit breaker to short-circuit repeated upstream failures."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout_seconds: float = 30.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout_seconds <= 0.0:
            raise ValueError("recovery_timeout_seconds must be > 0")
        self._failure_threshold = failure_threshold
        self._recovery_timeout_seconds = recovery_timeout_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._opened_at: float | None = None
        self._half_open_in_flight = False

    @property
    def state(self) -> CircuitState:
        """Current effective circuit state."""
        with self._lock:
            if (
                self._state is CircuitState.OPEN
                and self._opened_at is not None
                and (self._clock() - self._opened_at) >= self._recovery_timeout_seconds
            ):
                return CircuitState.HALF_OPEN
            return self._state

    @property
    def consecutive_failures(self) -> int:
        """Number of consecutive failures recorded in the current streak."""
        with self._lock:
            return self._consecutive_failures

    def allow_request(self) -> None:
        """Verify whether a request may proceed, transitioning open->half_open on cooldown."""
        with self._lock:
            if self._state is CircuitState.CLOSED:
                return

            now = self._clock()
            if self._state is CircuitState.OPEN:
                if self._opened_at is None:
                    self._opened_at = now
                elapsed = now - self._opened_at
                if elapsed < self._recovery_timeout_seconds:
                    raise CircuitOpenError(self._recovery_timeout_seconds - elapsed)
                self._state = CircuitState.HALF_OPEN
                self._half_open_in_flight = True
                return

            # HALF_OPEN: allow only a single probe request at a time.
            if self._half_open_in_flight:
                raise CircuitOpenError(self._recovery_timeout_seconds)
            self._half_open_in_flight = True

    def record_success(self) -> None:
        """Reset failure counters and close the circuit after a successful request."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._opened_at = None
            self._half_open_in_flight = False

    def record_failure(self) -> None:
        """Record a failure and open the circuit if the threshold is reached."""
        with self._lock:
            now = self._clock()
            if self._state is CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._opened_at = now
                self._half_open_in_flight = False
                return

            self._consecutive_failures += 1
            if self._consecutive_failures >= self._failure_threshold:
                self._state = CircuitState.OPEN
                self._opened_at = now
                self._half_open_in_flight = False
