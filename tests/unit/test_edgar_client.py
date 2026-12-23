"""Unit tests for the SEC EDGAR HTTP client, rate limiter, and circuit breaker."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from filing_analyst.ingest.edgar_client import (
    DisallowedHostError,
    EdgarClient,
    EdgarConfigError,
    EdgarHttpError,
    TickerNotFoundError,
)
from filing_analyst.ingest.rate_limit import (
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    RateLimiter,
)
from filing_analyst.settings import Settings


class FakeClock:
    """Thread-safe deterministic clock for testing rate limiting and backoff."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


def _make_settings(
    tmp_path: Path,
    user_agent: str | None = "FilingAnalyst qa@filinganalyst.org",
) -> Settings:
    return Settings(
        data_dir=tmp_path,
        edgar_user_agent=user_agent,
        edgar_max_rps=8.0,
    )


def test_missing_or_placeholder_user_agent_fails_clearly(tmp_path: Path) -> None:
    for bad_ua in (
        None,
        "",
        "   ",
        "FilingAnalyst",
        "FilingAnalyst your.email@example.com",
    ):
        with pytest.raises(EdgarConfigError):
            EdgarClient(settings=_make_settings(tmp_path, user_agent=bad_ua))


def test_user_agent_header_sent_on_requests(tmp_path: Path) -> None:
    captured_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(request.headers.get("User-Agent"))
        payload = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
        return httpx.Response(200, json=payload)

    clock = FakeClock()
    client = EdgarClient(
        settings=_make_settings(tmp_path, user_agent="FilingAnalyst ops@researchlab.org"),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
    )
    try:
        cik = client.resolve_cik("aapl")
    finally:
        client.close()

    assert cik == "0000320193"
    assert captured_headers == ["FilingAnalyst ops@researchlab.org"]


def test_rate_limiter_enforces_spacing_concurrently_real_clock() -> None:
    limiter = RateLimiter(max_rps=8.0)

    def worker(_: int) -> float:
        return limiter.acquire()

    with ThreadPoolExecutor(max_workers=4) as pool:
        timestamps = sorted(pool.map(worker, range(6)))

    deltas = [timestamps[i] - timestamps[i - 1] for i in range(1, len(timestamps))]
    assert len(deltas) == 5
    assert all(delta >= 0.125 for delta in deltas)
    assert time.monotonic() >= timestamps[-1]


def test_rate_limiter_rejects_above_sec_limit() -> None:
    with pytest.raises(ValueError):
        RateLimiter(max_rps=8.1)
    with pytest.raises(ValueError):
        RateLimiter(max_rps=0.0)


def test_client_concurrent_requests_respect_min_spacing(tmp_path: Path) -> None:
    clock = FakeClock()
    request_times: list[float] = []
    times_lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with times_lock:
            request_times.append(clock())
        return httpx.Response(200, content=b"%PDF-1.7\nhello", headers={"ETag": '"v1"'})

    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
    )
    urls = [
        f"https://www.sec.gov/Archives/edgar/data/320193/00003201932400000{i}/doc.pdf"
        for i in range(5)
    ]
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(client.fetch_bytes, urls))
    finally:
        client.close()

    assert len(results) == 5
    request_times.sort()
    deltas = [request_times[i] - request_times[i - 1] for i in range(1, len(request_times))]
    assert all(delta >= 0.125 for delta in deltas)


def test_ticker_lookup_and_submissions_listing_and_download(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url == "https://www.sec.gov/files/company_tickers.json":
            return httpx.Response(
                200,
                json={
                    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
                    "1": {"cik_str": 789019, "ticker": "MSFT", "title": "Microsoft Corp"},
                },
            )
        if url == "https://data.sec.gov/submissions/CIK0000320193.json":
            return httpx.Response(
                200,
                json={
                    "cik": "0000320193",
                    "filings": {
                        "recent": {
                            "accessionNumber": [
                                "0000320193-24-000123",
                                "0000320193-24-000100",
                            ],
                            "form": ["10-K", "10-Q"],
                            "filingDate": ["2024-11-01", "2024-08-02"],
                            "reportDate": ["2024-09-28", "2024-06-29"],
                            "primaryDocument": ["aapl-20240928.htm", "aapl-20240629.htm"],
                            "primaryDocDescription": ["10-K", "10-Q"],
                            "size": [12345, 6789],
                        }
                    },
                },
            )
        if (
            url
            == "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
        ):
            return httpx.Response(
                200,
                content=b"<html><body>Apple 10-K</body></html>",
                headers={"ETag": '"etag-10k"', "Content-Type": "text/html"},
            )
        return httpx.Response(404)

    clock = FakeClock()
    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
    )
    try:
        filings = client.list_filings("AAPL", forms=("10-K",))
        assert len(filings) == 1
        assert filings[0].cik == "0000320193"
        assert filings[0].accession_number == "0000320193-24-000123"
        assert filings[0].form == "10-K"

        download = client.download_filing(filings[0])
        assert download.content == b"<html><body>Apple 10-K</body></html>"
        assert download.sha256 == hashlib.sha256(download.content).hexdigest()
        assert download.from_cache is False
        assert download.cache_path.is_file()

        with pytest.raises(TickerNotFoundError):
            client.resolve_cik("ZZZZ")
    finally:
        client.close()

    # Unknown ticker lookup reused cached in-memory ticker map.
    assert len(calls) == 3


def test_retry_with_exponential_backoff(tmp_path: Path) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        if attempts == 2:
            return httpx.Response(503)
        return httpx.Response(200, content=b"ok")

    clock = FakeClock()
    retry_sleeps: list[float] = []

    def record_retry_sleep(delay: float) -> None:
        retry_sleeps.append(delay)
        clock.sleep(delay)

    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        max_retries=3,
        backoff_base_seconds=0.5,
        backoff_max_seconds=4.0,
        sleep=record_retry_sleep,
    )
    try:
        res = client.fetch_bytes("https://www.sec.gov/Archives/edgar/data/1/2/doc.txt")
    finally:
        client.close()

    assert attempts == 3
    assert res.content == b"ok"
    assert retry_sleeps == [1.0, 1.0]


def test_non_retryable_404_raises_immediately(tmp_path: Path) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(404)

    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=10.0, clock=clock)
    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        circuit_breaker=breaker,
        transport=httpx.MockTransport(handler),
        max_retries=3,
        sleep=clock.sleep,
    )
    try:
        with pytest.raises(EdgarHttpError) as exc_info:
            client.fetch_bytes("https://www.sec.gov/Archives/edgar/data/1/2/missing.htm")
    finally:
        client.close()

    assert exc_info.value.status_code == 404
    assert attempts == 1
    assert breaker.state is CircuitState.CLOSED


def test_circuit_breaker_opens_and_recovers(tmp_path: Path) -> None:
    should_fail = True
    transport_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        if should_fail:
            return httpx.Response(503)
        return httpx.Response(200, content=b"recovered")

    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=15.0, clock=clock)
    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        circuit_breaker=breaker,
        transport=httpx.MockTransport(handler),
        max_retries=1,
        backoff_base_seconds=0.1,
        sleep=clock.sleep,
    )
    url = "https://data.sec.gov/submissions/CIK0000320193.json"
    try:
        with pytest.raises(EdgarHttpError):
            client.fetch_bytes(url)
        assert breaker.state is CircuitState.CLOSED

        with pytest.raises(EdgarHttpError):
            client.fetch_bytes(url)
        assert breaker.state is CircuitState.OPEN

        calls_when_opened = transport_calls
        with pytest.raises(CircuitOpenError):
            client.fetch_bytes(url)
        assert transport_calls == calls_when_opened

        clock.advance(15.0)
        assert breaker.state is CircuitState.HALF_OPEN
        should_fail = False
        res = client.fetch_bytes(url)
        assert res.content == b"recovered"
        assert breaker.state is CircuitState.CLOSED
    finally:
        client.close()


def test_etag_and_sha256_caching_avoid_redownload(tmp_path: Path) -> None:
    payload = b"%PDF-1.4\nsample filing body"
    expected_sha = hashlib.sha256(payload).hexdigest()
    seen_if_none_match: list[str | None] = []
    transport_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal transport_hits
        transport_hits += 1
        inm = request.headers.get("If-None-Match")
        seen_if_none_match.append(inm)
        if inm == '"etag-abc"':
            return httpx.Response(304)
        return httpx.Response(200, content=payload, headers={"ETag": '"etag-abc"'})

    clock = FakeClock()
    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
    )
    url = "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/filing.pdf"
    try:
        first = client.download_filing(url)
        assert first.from_cache is False
        assert first.sha256 == expected_sha
        assert transport_hits == 1

        # Second fetch sends If-None-Match and reuses local blob on HTTP 304.
        second = client.download_filing(url)
        assert second.from_cache is True
        assert second.cache_hit_reason == "etag_304"
        assert second.content == payload
        assert seen_if_none_match == [None, '"etag-abc"']
        assert transport_hits == 2

        # Third fetch with expected_sha256 short-circuits before touching HTTP transport.
        third = client.download_filing(url, expected_sha256=expected_sha)
        assert third.from_cache is True
        assert third.cache_hit_reason == "sha256"
        assert third.content == payload
        assert transport_hits == 2
    finally:
        client.close()


def test_rejects_non_sec_hosts_and_http_without_request(tmp_path: Path) -> None:
    transport_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal transport_hits
        transport_hits += 1
        return httpx.Response(200, content=b"{}")

    clock = FakeClock()
    client = EdgarClient(
        settings=_make_settings(tmp_path),
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
    )
    bad_urls = [
        "http://www.sec.gov/files/company_tickers.json",
        "https://example.com/files/company_tickers.json",
        "https://www.sec.gov.evil.com/files/company_tickers.json",
        "https://user:pass@www.sec.gov/files/company_tickers.json",
        "https://www.sec.gov:8443/files/company_tickers.json",
    ]
    try:
        for bad_url in bad_urls:
            with pytest.raises(DisallowedHostError):
                client.fetch_bytes(bad_url)
    finally:
        client.close()

    assert transport_hits == 0


def test_meta_cache_records_expected_json_fields(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"sample-body",
            headers={"ETag": '"etag-1"', "Content-Type": "text/plain"},
        )

    clock = FakeClock()
    client = EdgarClient(
        settings=_make_settings(tmp_path),
        cache_dir=tmp_path / "edgar_cache",
        rate_limiter=RateLimiter(max_rps=8.0, clock=clock, sleep=clock.sleep),
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
    )
    try:
        result = client.fetch_bytes("https://www.sec.gov/Archives/edgar/data/1/2/sample.txt")
    finally:
        client.close()

    meta_files = list((tmp_path / "edgar_cache" / "http_meta").glob("*.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert meta["sha256"] == result.sha256
    assert meta["etag"] == '"etag-1"'
