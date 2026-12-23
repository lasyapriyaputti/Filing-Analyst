"""Unit tests for baseline PyMuPDF parsing and C0 fixed token chunking."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from tests.fixtures.make_fixtures import create_pdf_from_pages, create_three_page_pdf

from filing_analyst.chunk.fixed import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    chunk_document_elements,
    chunk_pages,
    load_embedding_tokenizer,
)
from filing_analyst.parse.baseline_parser import (
    PARSER_NAME,
    BaselineParseError,
    ParsedPage,
    parse_pdf,
    parse_pdf_to_elements,
)
from filing_analyst.settings import Settings


class WhitespaceTokenizer:
    """Deterministic bijective whitespace tokenizer for exact token-overlap assertions."""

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


@pytest.mark.unit
def test_three_page_fixture_baseline_parse_and_elements(tmp_path: Path) -> None:
    pdf_path, expected_texts = create_three_page_pdf(
        tmp_path / "three_page.pdf",
        tokens_per_page=(300, 300, 300),
    )
    parsed, elements = parse_pdf_to_elements("doc-1", pdf_path)

    assert parsed.parser_name == PARSER_NAME
    assert parsed.page_count == 3
    assert parsed.empty_pages == 0
    assert parsed.error_pages == 0
    assert [p.page_no for p in parsed.pages] == [1, 2, 3]
    assert [p.ordinal for p in parsed.pages] == [0, 1, 2]
    assert [p.text.split() for p in parsed.pages] == [t.split() for t in expected_texts]

    assert len(elements) == 3
    assert [e.page_no for e in elements] == [1, 2, 3]
    assert [e.ordinal for e in elements] == [0, 1, 2]
    assert all(e.document_id == "doc-1" and e.element_type == "other" for e in elements)


@pytest.mark.unit
def test_fixed_chunker_max_tokens_overlap_and_page_ranges(tmp_path: Path) -> None:
    pdf_path, _ = create_three_page_pdf(
        tmp_path / "three_page.pdf",
        tokens_per_page=(400, 400, 400),
    )
    parsed, elements = parse_pdf_to_elements("doc-1", pdf_path)
    tokenizer = WhitespaceTokenizer()

    chunks = chunk_document_elements(
        elements,
        tokenizer=tokenizer,
        chunk_size=DEFAULT_CHUNK_SIZE,
        chunk_overlap=DEFAULT_CHUNK_OVERLAP,
    )

    # 1200 total tokens with window=512, step=448 -> [0:512], [448:960], [896:1200]
    assert len(chunks) == 3
    assert [c.chunk_index for c in chunks] == [0, 1, 2]
    assert all(1 <= c.token_count <= 512 for c in chunks)
    assert [c.token_count for c in chunks] == [512, 512, 304]

    # Exact 64-token overlap between consecutive chunks.
    toks_0 = chunks[0].text.split()
    toks_1 = chunks[1].text.split()
    toks_2 = chunks[2].text.split()
    assert toks_0[-64:] == toks_1[:64]
    assert toks_1[-64:] == toks_2[:64]

    # Accurate 1-based page ranges across 400/400/400 token pages.
    assert (chunks[0].page_start, chunks[0].page_end) == (1, 2)
    assert (chunks[1].page_start, chunks[1].page_end) == (2, 3)
    assert (chunks[2].page_start, chunks[2].page_end) == (3, 3)

    assert chunks[0].element_ids == (elements[0].id, elements[1].id)
    assert chunks[1].element_ids == (elements[1].id, elements[2].id)
    assert chunks[2].element_ids == (elements[2].id,)
    assert parsed.page_count == 3


@pytest.mark.unit
def test_fixed_chunker_with_real_bge_embedding_tokenizer(tmp_path: Path) -> None:
    cache_dir = Path("data/cache/hf")
    if not (cache_dir / "models--BAAI--bge-base-en-v1.5").exists():
        pytest.skip("BAAI/bge-base-en-v1.5 tokenizer not present in local data/cache/hf")

    pdf_path, _ = create_three_page_pdf(
        tmp_path / "three_page_real_tok.pdf",
        tokens_per_page=(320, 320, 320),
    )
    parsed = parse_pdf(pdf_path)
    tokenizer = load_embedding_tokenizer(settings=Settings(hf_home=cache_dir))
    chunks = chunk_pages(parsed.pages, tokenizer=tokenizer)

    assert len(chunks) >= 2
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    for chunk in chunks:
        reencoded = tokenizer.encode(chunk.text, add_special_tokens=False)
        assert 1 <= chunk.token_count <= 512
        assert len(reencoded) <= 512
        assert 1 <= chunk.page_start <= chunk.page_end <= 3

    # Verify adjacent chunk overlap using the real BGE tokenizer.
    first_ids = tokenizer.encode(chunks[0].text, add_special_tokens=False)
    second_ids = tokenizer.encode(chunks[1].text, add_special_tokens=False)
    assert len(first_ids) >= 64
    assert first_ids[-64:] == second_ids[:64]


@pytest.mark.unit
def test_empty_pages_and_all_empty_pdf(tmp_path: Path) -> None:
    pdf_path, _ = create_three_page_pdf(
        tmp_path / "empty_middle.pdf",
        tokens_per_page=(550, 0, 200),
        empty_middle_page=True,
    )
    parsed = parse_pdf(pdf_path)
    assert parsed.page_count == 3
    assert parsed.empty_pages == 1
    assert parsed.pages[1].page_no == 2
    assert parsed.pages[1].is_empty is True

    tokenizer = WhitespaceTokenizer()
    chunks = chunk_pages(parsed.pages, tokenizer=tokenizer)
    assert len(chunks) == 2
    assert all(c.token_count <= 512 for c in chunks)
    # Chunk 0 fits entirely on page 1 (tokens 0..511); Chunk 1 spans page 1 overlap -> page 3.
    assert (chunks[0].page_start, chunks[0].page_end) == (1, 1)
    assert (chunks[1].page_start, chunks[1].page_end) == (1, 3)

    all_empty_pdf = create_pdf_from_pages(tmp_path / "all_empty.pdf", ["", "   \n", None])
    parsed_empty = parse_pdf(all_empty_pdf)
    assert parsed_empty.page_count == 3
    assert parsed_empty.empty_pages == 3
    assert chunk_pages(parsed_empty.pages, tokenizer=tokenizer) == []


@pytest.mark.unit
def test_baseline_parser_error_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(BaselineParseError):
        parse_pdf(tmp_path / "does_not_exist.pdf")

    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"not a pdf")
    with pytest.raises(BaselineParseError):
        parse_pdf(corrupt_pdf)

    # Simulate single-page text extraction failure while preserving sibling pages.
    class _BrokenPage:
        def get_text(self, mode: str) -> str:
            del mode
            raise RuntimeError("broken content stream")

    class _GoodPage:
        def get_text(self, mode: str) -> str:
            del mode
            return "recovered page text"

    class _FakeDoc:
        needs_pass = False

        def __len__(self) -> int:
            return 2

        def load_page(self, idx: int) -> object:
            return _BrokenPage() if idx == 0 else _GoodPage()

        def close(self) -> None:
            return None

    fake_pdf = tmp_path / "fake.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(pymupdf, "open", lambda path: _FakeDoc())

    parsed = parse_pdf(fake_pdf)
    assert parsed.page_count == 2
    assert parsed.error_pages == 1
    assert parsed.empty_pages == 1
    assert parsed.pages[0].page_no == 1
    assert parsed.pages[0].error == "broken content stream"
    assert parsed.pages[0].text == ""
    assert parsed.pages[1].page_no == 2
    assert parsed.pages[1].text == "recovered page text"


@pytest.mark.unit
def test_fixed_chunker_validation_and_char_vs_token_behavior() -> None:
    tokenizer = WhitespaceTokenizer()
    with pytest.raises(ValueError):
        chunk_pages([], tokenizer=tokenizer, chunk_size=0, chunk_overlap=0)
    with pytest.raises(ValueError):
        chunk_pages([], tokenizer=tokenizer, chunk_size=512, chunk_overlap=512)
    with pytest.raises(ValueError):
        chunk_pages([], tokenizer=tokenizer, chunk_size=512, chunk_overlap=-1)

    # Verify chunking splits by token count (512), not character length:
    # 520 single-letter words = 1039 chars, but requires 2 chunks under 512 tokens.
    words = [f"x{i:03d}" for i in range(520)]
    page = ParsedPage(page_no=1, ordinal=0, text=" ".join(words), is_empty=False)
    chunks = chunk_pages([page], tokenizer=tokenizer, chunk_size=512, chunk_overlap=64)
    assert len(chunks) == 2
    assert chunks[0].token_count == 512
    assert chunks[1].token_count == 72  # 520 - (512 - 64)
    assert len(chunks[0].text) > 2000
    assert SimpleNamespace(ok=True).ok
