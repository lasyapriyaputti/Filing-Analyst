"""Baseline PyMuPDF page-by-page PDF text parser."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pymupdf

from filing_analyst.db.models import DocumentElement
from filing_analyst.logging import get_logger

logger = get_logger(__name__)

PARSER_NAME = "pymupdf_baseline"
PARSER_VERSION: str = str(pymupdf.__version__)


class BaselineParseError(RuntimeError):
    """Raised when a PDF cannot be opened or validated for baseline parsing."""


@dataclass(frozen=True, slots=True)
class ParsedPage:
    """Single page extracted by PyMuPDF with 1-based numbering."""

    page_no: int
    ordinal: int
    text: str
    is_empty: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    """Complete page-level parse output for one PDF document."""

    pdf_path: Path
    parser_name: str
    parser_version: str
    page_count: int
    pages: tuple[ParsedPage, ...]
    empty_pages: int
    error_pages: int

    def to_document_elements(self, document_id: str) -> list[DocumentElement]:
        """Convert parsed pages into page-level ``DocumentElement`` ORM rows."""
        elements: list[DocumentElement] = []
        for page in self.pages:
            ref = (
                f"{self.parser_name}:page:{page.page_no}:error"
                if page.error is not None
                else f"{self.parser_name}:page:{page.page_no}"
            )
            elements.append(
                DocumentElement(
                    id=str(uuid4()),
                    document_id=document_id,
                    ordinal=page.ordinal,
                    element_type="other",
                    page_no=page.page_no,
                    text=page.text,
                    parser_ref=ref,
                )
            )
        return elements


def _normalize_page_text(raw_text: object) -> str:
    if not isinstance(raw_text, str):
        return ""
    return raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()


def parse_pdf(pdf_path: Path, *, max_pages: int | None = None) -> ParsedDocument:
    """Extract PDF text page by page using PyMuPDF, preserving 1-based page numbers."""
    if not pdf_path.is_file():
        raise BaselineParseError(f"PDF file does not exist: {pdf_path}")

    try:
        open_pdf: Any = pymupdf.open
        doc: Any = open_pdf(pdf_path)
    except (RuntimeError, ValueError, OSError) as exc:
        raise BaselineParseError(f"Failed to open PDF {pdf_path}: {exc}") from exc

    try:
        if doc.needs_pass:
            raise BaselineParseError(f"Encrypted PDF requires a password: {pdf_path}")

        page_count = len(doc)
        if max_pages is not None and page_count > max_pages:
            raise BaselineParseError(
                f"PDF {pdf_path} has {page_count} pages, exceeding max_pages={max_pages}"
            )

        parsed_pages: list[ParsedPage] = []
        empty_pages = 0
        error_pages = 0

        for page_index in range(page_count):
            page_no = page_index + 1
            try:
                page: Any = doc.load_page(page_index)
                raw_text = page.get_text("text")
                text = _normalize_page_text(raw_text)
                error: str | None = None
            except (RuntimeError, ValueError, OSError) as exc:
                text = ""
                error = str(exc)
                error_pages += 1
                logger.warning(
                    "baseline_page_extract_error",
                    pdf_path=str(pdf_path),
                    page_no=page_no,
                    error=error,
                )

            is_empty = text == ""
            if is_empty:
                empty_pages += 1

            parsed_pages.append(
                ParsedPage(
                    page_no=page_no,
                    ordinal=page_index,
                    text=text,
                    is_empty=is_empty,
                    error=error,
                )
            )
    finally:
        doc.close()

    return ParsedDocument(
        pdf_path=pdf_path,
        parser_name=PARSER_NAME,
        parser_version=PARSER_VERSION,
        page_count=page_count,
        pages=tuple(parsed_pages),
        empty_pages=empty_pages,
        error_pages=error_pages,
    )


def parse_pdf_to_elements(
    document_id: str,
    pdf_path: Path,
    *,
    max_pages: int | None = None,
) -> tuple[ParsedDocument, list[DocumentElement]]:
    """Parse a PDF and materialize page-level ``DocumentElement`` rows."""
    parsed = parse_pdf(pdf_path, max_pages=max_pages)
    return parsed, parsed.to_document_elements(document_id)
