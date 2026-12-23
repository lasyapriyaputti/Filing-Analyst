"""Repository for documents, document elements, and ingestion runs."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from filing_analyst.db.models import Collection, Company, Document, DocumentElement, IngestionRun


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class DocumentRepository:
    """Data access helpers for ``documents`` and related parsing artifacts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, document_id: str) -> Document | None:
        """Fetch a document by primary key."""
        return self._session.get(Document, document_id)

    def get_by_sha256(self, collection_id: str, file_sha256: str) -> Document | None:
        """Fetch a document by collection and lowercase SHA-256 digest."""
        stmt = select(Document).where(
            Document.collection_id == collection_id,
            Document.file_sha256 == file_sha256.lower(),
        )
        return self._session.scalar(stmt)

    def get_by_name(self, collection_id: str, doc_name: str) -> Document | None:
        """Fetch a document by collection and document name."""
        stmt = select(Document).where(
            Document.collection_id == collection_id,
            Document.doc_name == doc_name,
        )
        return self._session.scalar(stmt)

    def list_by_collection(
        self, collection_id: str, *, include_superseded: bool = False
    ) -> list[Document]:
        """List documents in a collection, excluding superseded ones by default."""
        stmt = select(Document).where(Document.collection_id == collection_id)
        if not include_superseded:
            stmt = stmt.where(Document.is_superseded.is_(False))
        stmt = stmt.order_by(Document.created_at.desc())
        return list(self._session.scalars(stmt).all())

    def create(self, document: Document) -> Document:
        """Persist a new Document with normalized lowercase SHA-256."""
        document.file_sha256 = document.file_sha256.lower()
        self._session.add(document)
        self._session.flush()
        return document

    def update_status(
        self,
        document_id: str,
        status: str,
        *,
        status_detail: str | None = None,
        indexed_at: datetime | None = None,
    ) -> Document | None:
        """Update document lifecycle status and timestamps."""
        doc = self.get_by_id(document_id)
        if doc is None:
            return None
        doc.status = status
        doc.status_detail = status_detail
        doc.updated_at = _utc_now()
        if indexed_at is not None:
            doc.indexed_at = indexed_at
        self._session.flush()
        return doc

    def mark_superseded(self, document_id: str) -> Document | None:
        """Mark an older document version as superseded."""
        doc = self.get_by_id(document_id)
        if doc is None:
            return None
        doc.is_superseded = True
        doc.status = "superseded"
        doc.updated_at = _utc_now()
        self._session.flush()
        return doc

    def replace_elements(
        self, document_id: str, elements: Sequence[DocumentElement]
    ) -> list[DocumentElement]:
        """Replace all parsed elements for a document."""
        self._session.execute(
            delete(DocumentElement).where(DocumentElement.document_id == document_id)
        )
        for element in elements:
            element.document_id = document_id
        self._session.add_all(elements)
        self._session.flush()
        return list(elements)

    def list_elements(self, document_id: str) -> list[DocumentElement]:
        """Return parsed elements for a document ordered by ordinal."""
        stmt = (
            select(DocumentElement)
            .where(DocumentElement.document_id == document_id)
            .order_by(DocumentElement.ordinal.asc())
        )
        return list(self._session.scalars(stmt).all())

    def add_ingestion_run(self, run: IngestionRun) -> IngestionRun:
        """Persist an ingestion run row."""
        self._session.add(run)
        self._session.flush()
        return run

    def get_collection_by_name(self, name: str) -> Collection | None:
        """Fetch a collection by unique name."""
        stmt = select(Collection).where(Collection.name == name)
        return self._session.scalar(stmt)

    def ensure_collection(
        self,
        *,
        name: str,
        description: str | None = None,
        is_public: bool = False,
    ) -> Collection:
        """Fetch or create a collection row by unique name."""
        existing = self.get_collection_by_name(name)
        if existing is not None:
            if description is not None:
                existing.description = description
            existing.is_public = is_public
            self._session.flush()
            return existing

        created = Collection(
            id=str(uuid4()),
            name=name,
            description=description,
            is_public=is_public,
        )
        self._session.add(created)
        self._session.flush()
        return created

    def get_company_by_cik(self, cik: str) -> Company | None:
        """Fetch a company by its 10-digit zero-padded CIK."""
        stmt = select(Company).where(Company.cik == cik.strip().zfill(10))
        return self._session.scalar(stmt)

    def upsert_company(
        self,
        *,
        cik: str,
        ticker: str | None,
        name: str,
        aliases: Sequence[str] | None = None,
        sector_gics: str | None = None,
        fiscal_year_end_mmdd: str | None = None,
    ) -> Company:
        """Fetch or update a company row keyed by CIK."""
        normalized_cik = cik.strip().zfill(10)
        existing = self.get_company_by_cik(normalized_cik)
        if existing is not None:
            existing.ticker = ticker
            existing.name = name
            if aliases is not None:
                existing.aliases = list(aliases)
            if sector_gics is not None:
                existing.sector_gics = sector_gics
            if fiscal_year_end_mmdd is not None:
                existing.fiscal_year_end_mmdd = fiscal_year_end_mmdd
            self._session.flush()
            return existing

        created = Company(
            id=str(uuid4()),
            cik=normalized_cik,
            ticker=ticker,
            name=name,
            aliases=list(aliases) if aliases is not None else [],
            sector_gics=sector_gics,
            fiscal_year_end_mmdd=fiscal_year_end_mmdd,
        )
        self._session.add(created)
        self._session.flush()
        return created

    def register_manifest_document(
        self,
        *,
        collection_id: str,
        company_id: str,
        doc_name: str,
        form_type: str,
        fiscal_year: int | None,
        fiscal_period: str | None,
        source: str,
        source_url: str | None,
        source_format: str,
        file_sha256: str,
        storage_uri: str,
        page_count: int | None = None,
        accession_no: str | None = None,
    ) -> tuple[Document, bool]:
        """Idempotently register a corpus manifest document; returns ``(doc, created)``."""
        normalized_sha = file_sha256.strip().lower()
        by_name = self.get_by_name(collection_id, doc_name)
        by_sha = self.get_by_sha256(collection_id, normalized_sha)

        if by_name is not None and by_name.file_sha256 != normalized_sha:
            raise ValueError(
                f"Document {doc_name!r} already exists in collection {collection_id} "
                f"with different SHA-256 ({by_name.file_sha256} != {normalized_sha})."
            )
        if by_sha is not None and by_sha.doc_name != doc_name:
            raise ValueError(
                f"File SHA-256 {normalized_sha} already exists in collection {collection_id} "
                f"under different doc_name ({by_sha.doc_name!r} != {doc_name!r})."
            )

        existing = by_name or by_sha
        if existing is not None:
            existing.company_id = company_id
            existing.form_type = form_type
            existing.fiscal_year = fiscal_year
            existing.fiscal_period = fiscal_period
            existing.source = source
            existing.source_url = source_url
            existing.source_format = source_format
            existing.storage_uri = storage_uri
            if page_count is not None and existing.page_count is None:
                existing.page_count = page_count
            if accession_no is not None:
                existing.accession_no = accession_no
            existing.updated_at = _utc_now()
            self._session.flush()
            return existing, False

        created = Document(
            id=str(uuid4()),
            collection_id=collection_id,
            company_id=company_id,
            doc_name=doc_name,
            accession_no=accession_no,
            form_type=form_type,
            fiscal_year=fiscal_year,
            fiscal_period=fiscal_period,
            source=source,
            source_url=source_url,
            source_format=source_format,
            file_sha256=normalized_sha,
            storage_uri=storage_uri,
            page_count=page_count,
            status="pending",
        )
        return self.create(created), True

    def update_parse_result(
        self,
        document_id: str,
        *,
        page_count: int,
        parser_name: str,
        parser_version: str,
        status: str,
        status_detail: str | None = None,
    ) -> Document | None:
        """Persist parser metadata and lifecycle status on a document row."""
        doc = self.get_by_id(document_id)
        if doc is None:
            return None
        doc.page_count = page_count
        doc.parser_name = parser_name
        doc.parser_version = parser_version
        doc.status = status
        doc.status_detail = status_detail
        doc.updated_at = _utc_now()
        self._session.flush()
        return doc

    def complete_ingestion_run(
        self,
        run_id: str,
        *,
        status: str,
        stats: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> IngestionRun | None:
        """Finalize an ``IngestionRun`` with status, metrics, and timestamp."""
        run = self._session.get(IngestionRun, run_id)
        if run is None:
            return None
        run.status = status
        run.finished_at = _utc_now()
        if stats is not None:
            run.stats = stats
        run.error = error
        self._session.flush()
        return run
