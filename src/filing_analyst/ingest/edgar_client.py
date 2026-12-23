"""Official SEC EDGAR HTTP client with rate limiting, retries, caching, and circuit breaker."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from filing_analyst.ingest.rate_limit import CircuitBreaker, RateLimiter
from filing_analyst.logging import get_logger
from filing_analyst.settings import Settings, get_settings

logger = get_logger(__name__)

ALLOWED_SEC_HOSTS: frozenset[str] = frozenset({"www.sec.gov", "data.sec.gov"})
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL_TEMPLATE = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVES_URL_TEMPLATE = "https://www.sec.gov/Archives/edgar/data/{cik_num}/{accession_nodash}/{doc}"
PLACEHOLDER_EMAIL = "your.email@example.com"
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({403, 429, 500, 502, 503, 504})


class EdgarError(Exception):
    """Base exception for SEC EDGAR client errors."""


class EdgarConfigError(EdgarError, ValueError):
    """Raised when required EDGAR client configuration is missing or invalid."""


class DisallowedHostError(EdgarError, ValueError):
    """Raised when a URL targets a non-SEC host or disallowed URI scheme."""


class TickerNotFoundError(EdgarError, LookupError):
    """Raised when a ticker symbol cannot be mapped to a SEC CIK."""


class EdgarHttpError(EdgarError):
    """Raised when an HTTP request to SEC EDGAR fails permanently."""

    def __init__(self, status_code: int, url: str, message: str = "") -> None:
        self.status_code = status_code
        self.url = url
        detail = f" ({message})" if message else ""
        super().__init__(f"SEC EDGAR HTTP {status_code} for {url}{detail}")


@dataclass(frozen=True, slots=True)
class EdgarFiling:
    """Normalized metadata for a single SEC filing entry."""

    cik: str
    accession_number: str
    form: str
    filing_date: str
    report_date: str | None
    primary_document: str
    primary_doc_description: str
    document_url: str
    size: int | None = None


@dataclass(frozen=True, slots=True)
class EdgarDownloadResult:
    """Result of downloading or reusing a cached SEC EDGAR document."""

    url: str
    sha256: str
    content: bytes
    cache_path: Path
    etag: str | None
    content_type: str | None
    from_cache: bool
    cache_hit_reason: str | None = None


def validate_user_agent(user_agent: str | None) -> str:
    """Validate declared SEC User-Agent string (`<AppName> <contact@domain>`)."""
    if user_agent is None or not user_agent.strip():
        raise EdgarConfigError(
            "FA_EDGAR_USER_AGENT must be set to a declared '<AppName> <email>' value."
        )
    cleaned = user_agent.strip()
    if PLACEHOLDER_EMAIL in cleaned.casefold():
        raise EdgarConfigError(
            "FA_EDGAR_USER_AGENT still uses placeholder 'your.email@example.com'; "
            "configure a real contact User-Agent."
        )
    tokens = cleaned.split()
    has_email = any("@" in tok and "." in tok.split("@", 1)[1] for tok in tokens)
    if len(tokens) < 2 or not has_email:
        raise EdgarConfigError(
            "FA_EDGAR_USER_AGENT must include an application name and contact email "
            "(for example: 'FilingAnalyst research@yourdomain.org')."
        )
    return cleaned


def validate_sec_url(url: str) -> str:
    """Ensure a URL uses HTTPS and targets only an official SEC EDGAR host."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        raise DisallowedHostError(f"Only https:// URLs are permitted for SEC EDGAR, got {url!r}")
    if host not in ALLOWED_SEC_HOSTS:
        raise DisallowedHostError(
            f"Host {host!r} is not an allowed SEC host {sorted(ALLOWED_SEC_HOSTS)}"
        )
    if parts.username is not None or parts.password is not None or parts.port is not None:
        raise DisallowedHostError(f"URL credentials and custom ports are disallowed: {url!r}")
    return url


def normalize_cik(cik: str | int) -> str:
    """Normalize a CIK integer or string to a 10-digit zero-padded string."""
    raw = str(cik).strip()
    if not raw.isdigit():
        raise ValueError(f"CIK must contain only digits, got {cik!r}")
    num = int(raw)
    if num <= 0:
        raise ValueError(f"CIK must be positive, got {cik!r}")
    return f"{num:010d}"


def _build_archive_url(cik10: str, accession_number: str, primary_document: str) -> str:
    doc = primary_document.strip().lstrip("/")
    if not doc or ".." in doc.split("/") or "://" in doc:
        raise ValueError(f"Invalid primary_document path: {primary_document!r}")
    accession_nodash = accession_number.replace("-", "").strip()
    if not accession_nodash.isdigit():
        raise ValueError(f"Invalid accession_number: {accession_number!r}")
    return ARCHIVES_URL_TEMPLATE.format(
        cik_num=int(cik10),
        accession_nodash=accession_nodash,
        doc=doc,
    )


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EdgarClient:
    """SEC EDGAR API & document client bounded to official SEC hosts."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        cache_dir: Path | None = None,
        rate_limiter: RateLimiter | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        backoff_max_seconds: float = 8.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        resolved_settings = settings or get_settings()
        self._user_agent = validate_user_agent(resolved_settings.edgar_user_agent)
        self._max_retries = max(0, max_retries)
        self._backoff_base = max(0.0, backoff_base_seconds)
        self._backoff_max = max(self._backoff_base, backoff_max_seconds)
        self._sleep = sleep

        base_cache_dir = cache_dir or (resolved_settings.data_dir / "cache" / "edgar")
        self._meta_cache_dir = base_cache_dir / "http_meta"
        self._blob_cache_dir = base_cache_dir / "blobs"
        self._meta_cache_dir.mkdir(parents=True, exist_ok=True)
        self._blob_cache_dir.mkdir(parents=True, exist_ok=True)

        self._rate_limiter = rate_limiter or RateLimiter(max_rps=resolved_settings.edgar_max_rps)
        self._circuit_breaker = circuit_breaker or CircuitBreaker()
        self._client = httpx.Client(
            headers={"User-Agent": self._user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=timeout_seconds,
            follow_redirects=False,
            transport=transport,
        )
        self._owns_client = True
        self._ticker_map: dict[str, str] | None = None

    def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> EdgarClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @property
    def user_agent(self) -> str:
        """Validated User-Agent header sent on all SEC requests."""
        return self._user_agent

    @property
    def rate_limiter(self) -> RateLimiter:
        """Rate limiter governing SEC requests."""
        return self._rate_limiter

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        """Circuit breaker guarding upstream SEC calls."""
        return self._circuit_breaker

    def resolve_cik(self, ticker: str, *, force_refresh: bool = False) -> str:
        """Resolve an equity ticker symbol to a 10-digit zero-padded SEC CIK."""
        symbol = ticker.strip().upper()
        if not symbol:
            raise ValueError("Ticker symbol must not be empty.")

        if self._ticker_map is None or force_refresh:
            download = self.fetch_bytes(COMPANY_TICKERS_URL)
            payload = json.loads(download.content.decode("utf-8"))
            mapping: dict[str, str] = {}
            for entry in payload.values():
                if not isinstance(entry, dict):
                    continue
                entry_ticker = str(entry.get("ticker", "")).strip().upper()
                cik_raw = entry.get("cik_str")
                if entry_ticker and cik_raw is not None:
                    mapping[entry_ticker] = normalize_cik(cik_raw)
            self._ticker_map = mapping

        cik = self._ticker_map.get(symbol)
        if cik is None:
            raise TickerNotFoundError(f"Ticker {symbol!r} not found in SEC company_tickers.json")
        return cik

    def list_filings(
        self,
        cik_or_ticker: str | int,
        *,
        forms: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[EdgarFiling]:
        """List recent filings from SEC submissions JSON for a CIK or ticker."""
        raw = str(cik_or_ticker).strip()
        cik10 = normalize_cik(raw) if raw.isdigit() else self.resolve_cik(raw)
        url = SUBMISSIONS_URL_TEMPLATE.format(cik=cik10)
        download = self.fetch_bytes(url)
        data = json.loads(download.content.decode("utf-8"))

        recent = data.get("filings", {}).get("recent", {})
        if not isinstance(recent, dict):
            return []

        accessions = recent.get("accessionNumber", [])
        form_list = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        report_dates = recent.get("reportDate", [])
        primary_docs = recent.get("primaryDocument", [])
        descriptions = recent.get("primaryDocDescription", [])
        sizes = recent.get("size", [])

        allowed_forms = {f.strip().upper() for f in forms} if forms else None
        results: list[EdgarFiling] = []

        for idx, accession in enumerate(accessions):
            form = str(form_list[idx]).strip() if idx < len(form_list) else ""
            if allowed_forms is not None and form.upper() not in allowed_forms:
                continue
            primary_doc = str(primary_docs[idx]).strip() if idx < len(primary_docs) else ""
            if not primary_doc:
                continue

            filing_date = str(filing_dates[idx]).strip() if idx < len(filing_dates) else ""
            report_date_raw = str(report_dates[idx]).strip() if idx < len(report_dates) else ""
            desc = str(descriptions[idx]).strip() if idx < len(descriptions) else ""
            raw_size = sizes[idx] if idx < len(sizes) else None
            size = int(raw_size) if isinstance(raw_size, int) else None

            doc_url = _build_archive_url(cik10, str(accession), primary_doc)
            results.append(
                EdgarFiling(
                    cik=cik10,
                    accession_number=str(accession).strip(),
                    form=form,
                    filing_date=filing_date,
                    report_date=report_date_raw or None,
                    primary_document=primary_doc,
                    primary_doc_description=desc,
                    document_url=doc_url,
                    size=size,
                )
            )
            if limit is not None and len(results) >= limit:
                break

        return results

    def download_filing(
        self,
        filing: EdgarFiling | str,
        *,
        expected_sha256: str | None = None,
    ) -> EdgarDownloadResult:
        """Download a filing's primary document using ETag and SHA-256 caching."""
        url = filing.document_url if isinstance(filing, EdgarFiling) else filing
        return self.fetch_bytes(url, expected_sha256=expected_sha256)

    def fetch_bytes(
        self,
        url: str,
        *,
        expected_sha256: str | None = None,
    ) -> EdgarDownloadResult:
        """Fetch an official SEC URL with rate limiting, retries, circuit breaker, and caching."""
        validated_url = validate_sec_url(url)

        if expected_sha256:
            cached_by_hash = self._load_blob_if_valid(expected_sha256)
            if cached_by_hash is not None:
                blob_path, content = cached_by_hash
                logger.info(
                    "edgar_cache_hit",
                    url=validated_url,
                    reason="sha256",
                    sha256=expected_sha256,
                )
                return EdgarDownloadResult(
                    url=validated_url,
                    sha256=expected_sha256,
                    content=content,
                    cache_path=blob_path,
                    etag=None,
                    content_type=None,
                    from_cache=True,
                    cache_hit_reason="sha256",
                )

        meta = self._read_url_meta(validated_url)
        request_headers: dict[str, str] = {}
        cached_blob: tuple[Path, bytes] | None = None
        if meta is not None:
            meta_sha = meta.get("sha256")
            if isinstance(meta_sha, str):
                cached_blob = self._load_blob_if_valid(meta_sha)
            meta_etag = meta.get("etag")
            if cached_blob is not None and isinstance(meta_etag, str) and meta_etag:
                request_headers["If-None-Match"] = meta_etag

        response = self._request_with_retry(validated_url, headers=request_headers)

        if response.status_code == 304:
            if cached_blob is None or meta is None:
                raise EdgarHttpError(
                    304,
                    validated_url,
                    "received 304 Not Modified without a valid cached blob",
                )
            blob_path, content = cached_blob
            sha256 = str(meta["sha256"])
            logger.info("edgar_cache_hit", url=validated_url, reason="etag_304", sha256=sha256)
            return EdgarDownloadResult(
                url=validated_url,
                sha256=sha256,
                content=content,
                cache_path=blob_path,
                etag=meta.get("etag"),
                content_type=meta.get("content_type"),
                from_cache=True,
                cache_hit_reason="etag_304",
            )

        content = response.content
        sha256 = _sha256_hex(content)
        blob_path = self._store_blob(sha256, content)
        etag = response.headers.get("ETag") or response.headers.get("etag")
        content_type = response.headers.get("Content-Type") or response.headers.get("content-type")
        self._write_url_meta(
            validated_url,
            sha256=sha256,
            etag=etag,
            content_type=content_type,
        )
        return EdgarDownloadResult(
            url=validated_url,
            sha256=sha256,
            content=content,
            cache_path=blob_path,
            etag=etag,
            content_type=content_type,
            from_cache=False,
            cache_hit_reason=None,
        )

    def _request_with_retry(self, url: str, *, headers: dict[str, str]) -> httpx.Response:
        self._circuit_breaker.allow_request()
        last_exc: Exception | None = None

        for attempt in range(self._max_retries + 1):
            self._rate_limiter.acquire()
            try:
                response = self._client.get(url, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                logger.warning(
                    "edgar_request_transport_error",
                    url=url,
                    attempt=attempt + 1,
                    error=str(exc),
                )
                if attempt < self._max_retries:
                    self._sleep(self._compute_backoff(attempt, retry_after=None))
                    continue
                self._circuit_breaker.record_failure()
                raise EdgarError(
                    f"SEC EDGAR request failed after {attempt + 1} attempts: {url}"
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES:
                last_exc = EdgarHttpError(response.status_code, url, "retryable upstream status")
                logger.warning(
                    "edgar_retryable_status",
                    url=url,
                    status_code=response.status_code,
                    attempt=attempt + 1,
                )
                if attempt < self._max_retries:
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    self._sleep(self._compute_backoff(attempt, retry_after=retry_after))
                    continue
                self._circuit_breaker.record_failure()
                raise last_exc

            if response.status_code in (200, 304):
                self._circuit_breaker.record_success()
                return response

            if 300 <= response.status_code < 400:
                location = response.headers.get("Location", "")
                raise EdgarHttpError(
                    response.status_code,
                    url,
                    f"unexpected redirect to {location!r}",
                )

            raise EdgarHttpError(response.status_code, url)

        self._circuit_breaker.record_failure()
        raise EdgarError(f"SEC EDGAR request failed: {url}") from last_exc

    def _compute_backoff(self, attempt: int, *, retry_after: float | None) -> float:
        delay = min(self._backoff_max, self._backoff_base * float(2**attempt))
        if retry_after is not None:
            delay = min(self._backoff_max, max(delay, retry_after))
        return delay

    def _meta_path(self, url: str) -> Path:
        url_key = _sha256_hex(url.encode("utf-8"))
        return self._meta_cache_dir / f"{url_key}.json"

    def _blob_path(self, sha256: str) -> Path:
        return self._blob_cache_dir / sha256[:2] / f"{sha256}.bin"

    def _read_url_meta(self, url: str) -> dict[str, Any] | None:
        path = self._meta_path(url)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_url_meta(
        self,
        url: str,
        *,
        sha256: str,
        etag: str | None,
        content_type: str | None,
    ) -> None:
        path = self._meta_path(url)
        payload = {
            "url": url,
            "sha256": sha256,
            "etag": etag,
            "content_type": content_type,
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _store_blob(self, sha256: str, content: bytes) -> Path:
        path = self._blob_path(sha256)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file():
            path.write_bytes(content)
        return path

    def _load_blob_if_valid(self, sha256: str) -> tuple[Path, bytes] | None:
        normalized = sha256.strip().lower()
        if len(normalized) != 64:
            return None
        path = self._blob_path(normalized)
        if not path.is_file():
            return None
        content = path.read_bytes()
        if _sha256_hex(content) != normalized:
            return None
        return path, content


def _parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        parsed = float(raw.strip())
    except ValueError:
        return None
    return max(0.0, parsed)
