"""Index version definitions, collection naming, and compatibility checks."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from filing_analyst.chunk.fixed import (
    BASELINE_INDEX_VERSION,
    DEFAULT_EMBEDDING_MODEL,
)

INDEX_COLLECTION_PREFIX = "filings_chunks_"
DEFAULT_DENSE_MODEL = DEFAULT_EMBEDDING_MODEL
DEFAULT_DENSE_VECTOR_NAME = "dense"
DEFAULT_SPARSE_VECTOR_NAME = "bm25"
DEFAULT_SPARSE_MODEL = "Qdrant/bm25"

_VERSION_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_]{1,63}$")


class IncompatibleIndexVersionError(ValueError):
    """Raised when an index version conflicts with stored chunks or model settings."""


def validate_index_version(index_version: str) -> str:
    """Validate index version format suitable for Qdrant collection names."""
    cleaned = index_version.strip()
    if not _VERSION_PATTERN.match(cleaned):
        raise ValueError(
            f"Invalid index_version {index_version!r}; expected lowercase alphanumeric "
            "and underscores (length 2..64)."
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class IndexVersionSpec:
    """Declarative specification tying an ``index_version`` to its compatible pipeline."""

    index_version: str
    dense_model: str
    parser_strategy: str
    chunk_strategy: str
    sparse_model: str | None = DEFAULT_SPARSE_MODEL

    def __post_init__(self) -> None:
        validate_index_version(self.index_version)

    @property
    def collection_name(self) -> str:
        """Qdrant collection name for this index version."""
        return collection_name_for_version(self.index_version)

    def assert_compatible_models(self, stored_models: Iterable[str]) -> None:
        """Verify stored MySQL chunk models match this index version's dense model."""
        distinct = {m.strip() for m in stored_models if m and m.strip()}
        if not distinct:
            return
        if distinct != {self.dense_model}:
            raise IncompatibleIndexVersionError(
                f"Index version {self.index_version!r} expects dense_model={self.dense_model!r}, "
                f"but chunks in MySQL use {sorted(distinct)}. "
                "Create a new index_version when switching embedding models."
            )


KNOWN_INDEX_VERSIONS: dict[str, IndexVersionSpec] = {
    BASELINE_INDEX_VERSION: IndexVersionSpec(
        index_version=BASELINE_INDEX_VERSION,
        dense_model=DEFAULT_DENSE_MODEL,
        parser_strategy="pymupdf",
        chunk_strategy="c0",
        sparse_model=DEFAULT_SPARSE_MODEL,
    ),
}


def collection_name_for_version(index_version: str) -> str:
    """Compute canonical Qdrant collection name ``filings_chunks_<index_version>``."""
    return f"{INDEX_COLLECTION_PREFIX}{validate_index_version(index_version)}"


def resolve_index_spec(
    index_version: str = BASELINE_INDEX_VERSION,
    *,
    dense_model: str | None = None,
) -> IndexVersionSpec:
    """Resolve and compatibility-check an ``IndexVersionSpec``."""
    cleaned_version = validate_index_version(index_version)
    known = KNOWN_INDEX_VERSIONS.get(cleaned_version)
    if known is not None:
        if dense_model is not None and dense_model.strip() != known.dense_model:
            raise IncompatibleIndexVersionError(
                f"Registered index version {cleaned_version!r} is pinned to "
                f"dense_model={known.dense_model!r}, cannot override with {dense_model!r}. "
                "Define a new index_version instead."
            )
        return known

    resolved_model = (dense_model or DEFAULT_DENSE_MODEL).strip()
    if not resolved_model:
        raise ValueError("dense_model must not be empty.")
    return IndexVersionSpec(
        index_version=cleaned_version,
        dense_model=resolved_model,
        parser_strategy="custom",
        chunk_strategy="custom",
        sparse_model=DEFAULT_SPARSE_MODEL,
    )


def build_embedding_cache_key(model_name: str, revision: str, embed_text: str) -> str:
    """Return deterministic SHA-256 cache key for ``(model_name, revision, embed_text)``."""
    payload = f"{model_name}\0{revision}\0{embed_text}".encode()
    return hashlib.sha256(payload).hexdigest()


__all__ = [
    "BASELINE_INDEX_VERSION",
    "DEFAULT_DENSE_MODEL",
    "DEFAULT_DENSE_VECTOR_NAME",
    "DEFAULT_SPARSE_MODEL",
    "DEFAULT_SPARSE_VECTOR_NAME",
    "INDEX_COLLECTION_PREFIX",
    "IncompatibleIndexVersionError",
    "IndexVersionSpec",
    "KNOWN_INDEX_VERSIONS",
    "build_embedding_cache_key",
    "collection_name_for_version",
    "resolve_index_spec",
    "validate_index_version",
]
