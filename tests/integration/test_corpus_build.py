"""Integration tests for manifest corpus registration, parsing, and C0 chunking."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import delete, select
from tests.fixtures.make_fixtures import create_three_page_pdf
from typer.testing import CliRunner

from filing_analyst.cli.app import app, build_corpus_from_manifest
from filing_analyst.db.models import Collection, Company, Document
from filing_analyst.db.repositories import ChunkRepository, DocumentRepository
from filing_analyst.db.session import session_scope


class _WhitespaceTokenizer:
    def __init__(self) -> None:
        self._str_to_id: dict[str, int] = {}
        self._id_to_str: list[str] = []

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        del add_special_tokens
        ids: list[int] = []
        for token in text.split():
            tid = self._str_to_id.get(token)
            if tid is None:
                tid = len(self._id_to_str)
                self._str_to_id[token] = tid
                self._id_to_str.append(token)
            ids.append(tid)
        return ids

    def decode(self, token_ids: Sequence[int], skip_special_tokens: bool = True) -> str:
        del skip_special_tokens
        return " ".join(self._id_to_str[tid] for tid in token_ids)


@pytest.mark.integration
def test_corpus_build_registration_and_idempotent_repeats(tmp_path: Path) -> None:
    pdf_path, _ = create_three_page_pdf(
        tmp_path / "sample_10k.pdf",
        tokens_per_page=(400, 400, 400),
    )
    sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    suffix = uuid4().hex[:8]
    collection_name = f"test_corpus_{suffix}"
    test_cik = f"99{int(suffix, 16) % 100_000_000:08d}"
    manifest_path = tmp_path / "manifest.yaml"
    manifest_payload = {
        "manifest_version": "test_v1",
        "collection": {
            "name": collection_name,
            "description": "Temporary integration test collection",
            "is_public": False,
        },
        "companies": [
            {
                "cik": test_cik,
                "ticker": f"TST{suffix[:4].upper()}",
                "name": f"Test Corp {suffix}",
                "aliases": [f"Test {suffix}"],
                "sector_gics": "Technology",
                "fiscal_year_end_mmdd": "1231",
            }
        ],
        "documents": [
            {
                "cik": test_cik,
                "ticker": f"TST{suffix[:4].upper()}",
                "company_name": f"Test Corp {suffix}",
                "doc_name": f"TEST_{suffix}_10K",
                "form": "10-K",
                "fiscal_year": 2024,
                "fiscal_period": "FY",
                "path": str(pdf_path),
                "sha256": sha256,
                "url": "https://www.sec.gov/Archives/edgar/data/1/2/sample_10k.pdf",
                "page_count": 3,
            }
        ],
    }
    manifest_path.write_text(yaml.safe_dump(manifest_payload), encoding="utf-8")

    tokenizer = _WhitespaceTokenizer()
    try:
        # First build: registers document, extracts 3 elements, writes 3 C0 chunks.
        first = build_corpus_from_manifest(
            manifest_path=manifest_path,
            base_dir=tmp_path,
            index_version="idx_test_c0_v1",
            tokenizer=tokenizer,
        )
        assert first.documents_total == 1
        assert first.documents_created == 1
        assert first.documents_existing == 0
        assert first.documents_processed == 1
        assert first.documents_skipped == 0
        assert first.elements_written == 3
        assert first.chunks_written == 3

        # Second build (default): reuses registration and skips already-chunked doc.
        second = build_corpus_from_manifest(
            manifest_path=manifest_path,
            base_dir=tmp_path,
            index_version="idx_test_c0_v1",
            tokenizer=tokenizer,
        )
        assert second.documents_created == 0
        assert second.documents_existing == 1
        assert second.documents_processed == 0
        assert second.documents_skipped == 1
        assert second.elements_written == 0
        assert second.chunks_written == 0
        assert second.elements_total_seen == 3
        assert second.chunks_total_seen == 3

        # Forced third build: idempotently replaces elements and chunks without duplicating rows.
        third = build_corpus_from_manifest(
            manifest_path=manifest_path,
            base_dir=tmp_path,
            index_version="idx_test_c0_v1",
            tokenizer=tokenizer,
            force=True,
        )
        assert third.documents_created == 0
        assert third.documents_existing == 1
        assert third.documents_processed == 1
        assert third.elements_written == 3
        assert third.chunks_written == 3

        with session_scope() as session:
            doc_repo = DocumentRepository(session)
            chunk_repo = ChunkRepository(session)
            col = doc_repo.get_collection_by_name(collection_name)
            assert col is not None
            docs = doc_repo.list_by_collection(col.id)
            assert len(docs) == 1
            doc = docs[0]
            assert doc.status == "chunking"
            assert doc.page_count == 3

            elements = doc_repo.list_elements(doc.id)
            chunks = chunk_repo.list_by_document(doc.id, index_version="idx_test_c0_v1")
            assert len(elements) == 3
            assert len(chunks) == 3
            element_ids = {el.id for el in elements}
            assert all((c.token_count or 0) <= 512 for c in chunks)
            assert all(1 <= (c.page_start or 0) <= (c.page_end or 0) <= 3 for c in chunks)
            assert all(set(c.element_ids).issubset(element_ids) for c in chunks)

        # CLI invocation smoke check (uses real cached tokenizer if available).
        cache_dir = Path("data/cache/hf")
        if (cache_dir / "models--BAAI--bge-base-en-v1.5").exists():
            runner = CliRunner()
            res = runner.invoke(
                app,
                [
                    "corpus",
                    "build",
                    "--manifest",
                    str(manifest_path),
                    "--index-version",
                    "idx_test_c0_v1",
                ],
            )
            assert res.exit_code == 0, res.output
            assert "Corpus build complete" in res.output
    finally:
        with session_scope() as cleanup:
            col = cleanup.scalar(select(Collection).where(Collection.name == collection_name))
            if col is not None:
                cleanup.execute(delete(Document).where(Document.collection_id == col.id))
                cleanup.execute(delete(Collection).where(Collection.id == col.id))
            cleanup.execute(delete(Company).where(Company.cik == test_cik))
