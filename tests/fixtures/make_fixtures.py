"""Synthetic PDF fixture builders for parser and chunker verification."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pymupdf


def make_page_token_text(page_no: int, token_count: int, *, prefix: str = "page") -> str:
    """Build deterministic whitespace-delimited words aligned to BERT/BGE single tokens."""
    if token_count <= 0:
        return ""
    vocab_cycle = ("revenue", "income", "assets", "equity", "cash", "margin", "sales", "debt")
    words: list[str] = []
    idx = 0
    while len(words) < token_count:
        group = (prefix, str(page_no), vocab_cycle[idx % len(vocab_cycle)], str(100 + (idx % 900)))
        for token in group:
            words.append(token)
            if len(words) == token_count:
                break
        idx += 1
    lines = [" ".join(words[i : i + 12]) for i in range(0, len(words), 12)]
    return "\n".join(lines)


def create_pdf_from_pages(output_path: Path, page_texts: Sequence[str | None]) -> Path:
    """Create a multi-page PDF at ``output_path`` from per-page text strings."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    try:
        for text in page_texts:
            content = (text or "").strip()
            if not content:
                doc.new_page(width=612, height=792)
                continue

            lines = content.splitlines()
            fontsize = 8.0
            line_height = 10.0
            margin = 36.0
            required_height = max(792.0, margin * 2.0 + len(lines) * line_height + 24.0)
            page = doc.new_page(width=612.0, height=required_height)
            y = margin + fontsize
            for line in lines:
                page.insert_text((margin, y), line, fontname="helv", fontsize=fontsize)
                y += line_height

        doc.save(output_path)
    finally:
        doc.close()
    return output_path


def create_three_page_pdf(
    output_path: Path,
    *,
    tokens_per_page: tuple[int, int, int] = (300, 300, 300),
    empty_middle_page: bool = False,
) -> tuple[Path, list[str]]:
    """Generate a deterministic three-page PDF fixture and return ``(path, page_texts)``."""
    counts = (
        tokens_per_page[0],
        0 if empty_middle_page else tokens_per_page[1],
        tokens_per_page[2],
    )
    texts = [make_page_token_text(idx + 1, count) for idx, count in enumerate(counts)]
    create_pdf_from_pages(output_path, texts)
    return output_path, texts
