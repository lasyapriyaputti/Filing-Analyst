"""C0 baseline fixed-size token chunker (512 tokens, 64 overlap, embedding tokenizer)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from filing_analyst.db.models import Chunk, DocumentElement
from filing_analyst.parse.baseline_parser import ParsedPage
from filing_analyst.settings import Settings, get_settings

DEFAULT_CHUNK_SIZE = 512
DEFAULT_CHUNK_OVERLAP = 64
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-base-en-v1.5"
BASELINE_INDEX_VERSION = "idx_pymupdf_c0_bgebase_v1"


class TextTokenizer(Protocol):
    """Minimal embedding tokenizer interface required for fixed token chunking."""

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        """Encode ``text`` into integer token IDs without special tokens."""

    def decode(self, token_ids: Sequence[int], skip_special_tokens: bool = True) -> str:
        """Decode ``token_ids`` back into text."""


@dataclass(frozen=True, slots=True)
class FixedChunk:
    """One C0 chunk produced by sliding a token window across parsed pages."""

    chunk_index: int
    text: str
    embed_text: str
    token_count: int
    page_start: int
    page_end: int
    element_ids: tuple[str, ...]
    content_hash: str


@dataclass(frozen=True, slots=True)
class _StreamToken:
    token_id: int
    page_no: int
    element_id: str | None
    page_slot: int
    char_start: int | None
    char_end: int | None


@dataclass(frozen=True, slots=True)
class _PageInput:
    page_no: int
    text: str
    element_id: str | None


class HuggingFaceChunkTokenizer:
    """Wrapper around a HuggingFace fast/slow tokenizer with offset-span extraction."""

    def __init__(self, hf_tokenizer: Any, model_name: str) -> None:
        self._tokenizer = hf_tokenizer
        self.model_name = model_name

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        """Encode text using the underlying tokenizer without max-length warnings."""
        backend = getattr(self._tokenizer, "backend_tokenizer", None)
        if backend is not None and not add_special_tokens:
            encoding = backend.encode(text, add_special_tokens=False)
            return [int(tid) for tid in encoding.ids]
        ids = self._tokenizer.encode(
            text,
            add_special_tokens=add_special_tokens,
            truncation=False,
        )
        return [int(tid) for tid in ids]

    def decode(self, token_ids: Sequence[int], skip_special_tokens: bool = True) -> str:
        """Decode token IDs cleanly."""
        return str(self._tokenizer.decode(list(token_ids), skip_special_tokens=skip_special_tokens))

    def encode_with_offsets(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
        """Return token IDs and ``(char_start, char_end)`` spans against ``text``."""
        backend = getattr(self._tokenizer, "backend_tokenizer", None)
        if backend is not None:
            encoding = backend.encode(text, add_special_tokens=False)
            ids = [int(tid) for tid in encoding.ids]
            offsets = [(int(s), int(e)) for s, e in encoding.offsets]
            return ids, offsets

        encoded = self._tokenizer(
            text,
            add_special_tokens=False,
            truncation=False,
            return_offsets_mapping=True,
        )
        ids = [int(tid) for tid in encoded["input_ids"]]
        raw_offsets = encoded.get("offset_mapping", [])
        offsets = [(int(s), int(e)) for s, e in raw_offsets]
        return ids, offsets


def resolve_hf_cache_dir(settings: Settings | None = None) -> Path:
    """Resolve the HuggingFace cache directory cleanly, avoiding root '.' when unset."""
    resolved = settings or get_settings()
    if resolved.hf_home is not None and str(resolved.hf_home).strip() not in ("", "."):
        return resolved.hf_home
    return resolved.data_dir / "cache" / "hf"


@lru_cache(maxsize=4)
def _load_cached_tokenizer(model_name: str, cache_dir_str: str) -> HuggingFaceChunkTokenizer:
    from transformers import AutoTokenizer

    cache_path = Path(cache_dir_str)
    cache_path.mkdir(parents=True, exist_ok=True)
    try:
        hf_tok = AutoTokenizer.from_pretrained(
            model_name,
            cache_dir=str(cache_path),
            local_files_only=True,
        )
    except OSError:
        hf_tok = AutoTokenizer.from_pretrained(
            model_name,
            cache_dir=str(cache_path),
            local_files_only=False,
        )
    return HuggingFaceChunkTokenizer(hf_tok, model_name=model_name)


def load_embedding_tokenizer(
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    *,
    settings: Settings | None = None,
) -> HuggingFaceChunkTokenizer:
    """Load and cache the HuggingFace embedding tokenizer for ``model_name``."""
    cache_dir = resolve_hf_cache_dir(settings)
    return _load_cached_tokenizer(model_name, str(cache_dir.resolve()))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tokenize_page(
    tokenizer: TextTokenizer,
    page_text: str,
) -> tuple[list[int], list[tuple[int, int]] | None]:
    encode_offsets = getattr(tokenizer, "encode_with_offsets", None)
    if callable(encode_offsets):
        result = encode_offsets(page_text)
        ids, offsets = result
        if len(ids) == len(offsets):
            return list(ids), list(offsets)
    return list(tokenizer.encode(page_text, add_special_tokens=False)), None


def _render_window_text(
    window: Sequence[_StreamToken],
    page_texts: Sequence[str],
    tokenizer: TextTokenizer,
) -> str:
    if all(tok.char_start is not None and tok.char_end is not None for tok in window):
        segments: list[str] = []
        current_slot: int | None = None
        span_start: int | None = None
        span_end: int | None = None

        for tok in window:
            c_start = tok.char_start
            c_end = tok.char_end
            if c_start is None or c_end is None or c_end <= c_start:
                continue
            if tok.page_slot != current_slot:
                if current_slot is not None and span_start is not None and span_end is not None:
                    piece = page_texts[current_slot][span_start:span_end].strip()
                    if piece:
                        segments.append(piece)
                current_slot = tok.page_slot
                span_start = c_start
                span_end = c_end
            else:
                if span_start is None or c_start < span_start:
                    span_start = c_start
                if span_end is None or c_end > span_end:
                    span_end = c_end

        if current_slot is not None and span_start is not None and span_end is not None:
            piece = page_texts[current_slot][span_start:span_end].strip()
            if piece:
                segments.append(piece)

        if segments:
            return "\n\n".join(segments)

    return tokenizer.decode([tok.token_id for tok in window], skip_special_tokens=True).strip()


def _chunk_page_inputs(
    page_inputs: Sequence[_PageInput],
    *,
    tokenizer: TextTokenizer,
    chunk_size: int,
    chunk_overlap: int,
) -> list[FixedChunk]:
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be > 0, got {chunk_size}")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError(
            f"chunk_overlap must satisfy 0 <= chunk_overlap < chunk_size, "
            f"got overlap={chunk_overlap}, size={chunk_size}"
        )

    ordered_pages = sorted(page_inputs, key=lambda p: p.page_no)
    page_texts: list[str] = []
    stream: list[_StreamToken] = []

    for page in ordered_pages:
        cleaned = page.text.strip()
        if not cleaned:
            continue
        ids, offsets = _tokenize_page(tokenizer, cleaned)
        if not ids:
            continue
        slot = len(page_texts)
        page_texts.append(cleaned)
        for idx, token_id in enumerate(ids):
            char_start = offsets[idx][0] if offsets is not None else None
            char_end = offsets[idx][1] if offsets is not None else None
            stream.append(
                _StreamToken(
                    token_id=token_id,
                    page_no=page.page_no,
                    element_id=page.element_id,
                    page_slot=slot,
                    char_start=char_start,
                    char_end=char_end,
                )
            )

    if not stream:
        return []

    chunks: list[FixedChunk] = []
    total_tokens = len(stream)
    pos = 0

    while pos < total_tokens:
        end = min(total_tokens, pos + chunk_size)
        window = stream[pos:end]
        rendered = _render_window_text(window, page_texts, tokenizer)
        reencoded_len = len(tokenizer.encode(rendered, add_special_tokens=False)) if rendered else 0

        # Guard against edge-case WordPiece boundary expansion above chunk_size.
        while reencoded_len > chunk_size and end > pos + 1:
            end -= 1
            window = stream[pos:end]
            rendered = _render_window_text(window, page_texts, tokenizer)
            reencoded_len = (
                len(tokenizer.encode(rendered, add_special_tokens=False)) if rendered else 0
            )

        if rendered and reencoded_len > 0:
            if reencoded_len > chunk_size:
                # Single-token edge fallback: trim directly to decoded token limit.
                encoded_ids = tokenizer.encode(rendered, add_special_tokens=False)[:chunk_size]
                rendered = tokenizer.decode(encoded_ids, skip_special_tokens=True).strip()
                reencoded_len = len(tokenizer.encode(rendered, add_special_tokens=False))

            seen_elements: list[str] = []
            for tok in window:
                if tok.element_id is not None and tok.element_id not in seen_elements:
                    seen_elements.append(tok.element_id)

            page_start = min(tok.page_no for tok in window)
            page_end = max(tok.page_no for tok in window)
            chunks.append(
                FixedChunk(
                    chunk_index=len(chunks),
                    text=rendered,
                    embed_text=rendered,
                    token_count=reencoded_len,
                    page_start=page_start,
                    page_end=page_end,
                    element_ids=tuple(seen_elements),
                    content_hash=_sha256_hex(rendered),
                )
            )

        if end >= total_tokens:
            break

        next_pos = end - chunk_overlap
        pos = next_pos if next_pos > pos else pos + 1

    return chunks


def chunk_pages(
    pages: Sequence[ParsedPage],
    *,
    tokenizer: TextTokenizer | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    element_ids_by_page: Mapping[int, str] | None = None,
) -> list[FixedChunk]:
    """Chunk parsed pages using the C0 fixed token-window strategy."""
    resolved_tokenizer = tokenizer or load_embedding_tokenizer()
    inputs = [
        _PageInput(
            page_no=page.page_no,
            text=page.text,
            element_id=element_ids_by_page.get(page.page_no) if element_ids_by_page else None,
        )
        for page in pages
    ]
    return _chunk_page_inputs(
        inputs,
        tokenizer=resolved_tokenizer,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )


def chunk_document_elements(
    elements: Sequence[DocumentElement],
    *,
    tokenizer: TextTokenizer | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[FixedChunk]:
    """Chunk persisted ``DocumentElement`` rows preserving 1-based page attribution."""
    resolved_tokenizer = tokenizer or load_embedding_tokenizer()
    inputs = [
        _PageInput(
            page_no=el.page_no,
            text=el.text or "",
            element_id=el.id,
        )
        for el in elements
        if el.page_no is not None
    ]
    return _chunk_page_inputs(
        inputs,
        tokenizer=resolved_tokenizer,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )


def to_chunk_models(
    document_id: str,
    fixed_chunks: Sequence[FixedChunk],
    *,
    index_version: str = BASELINE_INDEX_VERSION,
    dense_model: str = DEFAULT_EMBEDDING_MODEL,
) -> list[Chunk]:
    """Materialize ``FixedChunk`` instances as SQLAlchemy ``Chunk`` ORM models."""
    return [
        Chunk(
            id=str(uuid4()),
            document_id=document_id,
            index_version=index_version,
            chunk_index=chunk.chunk_index,
            chunk_type="text",
            text=chunk.text,
            embed_text=chunk.embed_text,
            token_count=chunk.token_count,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            element_ids=list(chunk.element_ids),
            content_hash=chunk.content_hash,
            dense_model=dense_model,
        )
        for chunk in fixed_chunks
    ]
