"""Repository for documents, document elements, and ingestion runs."""

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from filing_analyst.db.models import Document, DocumentElement, IngestionRun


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
