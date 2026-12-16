"""Integration smoke tests verifying local MySQL 8.4 and Qdrant services."""

import re
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams
from sqlalchemy import create_engine, text

from filing_analyst.settings import get_settings

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}


def _parse_semver(raw: str) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
    assert match is not None, f"Could not parse semantic version from {raw!r}"
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


@pytest.mark.integration
def test_mysql_services_up() -> None:
    settings = get_settings()
    assert settings.database_url is not None, (
        "FA_DATABASE_URL is not configured; set it in .env after running scripts/setup_mysql.sql."
    )

    dsn = settings.database_url.get_secret_value()
    parsed = urlparse(dsn)
    assert parsed.hostname in _LOOPBACK_HOSTS, (
        f"MySQL must bind to loopback (127.0.0.1/localhost), got {parsed.hostname!r}"
    )

    engine = create_engine(dsn, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            ping = conn.execute(text("SELECT 1")).scalar_one()
            assert ping == 1
            version = str(conn.execute(text("SELECT VERSION()")).scalar_one())
            assert version.startswith("8.4."), f"Expected MySQL 8.4.x, got {version!r}"
    finally:
        engine.dispose()


@pytest.mark.integration
def test_qdrant_services_up() -> None:
    settings = get_settings()
    parsed = urlparse(settings.qdrant_url)
    assert parsed.hostname in _LOOPBACK_HOSTS, (
        f"Qdrant must bind to loopback (127.0.0.1/localhost), got {parsed.hostname!r}"
    )

    api_key = settings.qdrant_api_key.get_secret_value() if settings.qdrant_api_key else None
    headers = {"api-key": api_key} if api_key else {}

    resp = httpx.get(f"{settings.qdrant_url}/", headers=headers, timeout=5.0)
    resp.raise_for_status()
    version_str = str(resp.json().get("version", ""))
    assert _parse_semver(version_str) >= (1, 16, 0), (
        f"Expected Qdrant >= 1.16.0, got {version_str!r}"
    )

    client = QdrantClient(url=settings.qdrant_url, api_key=api_key, timeout=5)
    collection_name = f"_test_services_up_{uuid4().hex[:8]}"
    try:
        client.create_collection(
            collection_name=collection_name,
            vectors_config=VectorParams(size=4, distance=Distance.COSINE),
        )
        assert client.collection_exists(collection_name)
    finally:
        if client.collection_exists(collection_name):
            client.delete_collection(collection_name)
        client.close()

    verify_client = QdrantClient(url=settings.qdrant_url, api_key=api_key, timeout=5)
    try:
        assert not verify_client.collection_exists(collection_name)
    finally:
        verify_client.close()
