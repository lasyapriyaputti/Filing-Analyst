"""Dense embedding generation with model-driven dimensions, batching, and disk caching."""

from __future__ import annotations

import math
import sqlite3
from array import array
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from filing_analyst.chunk.fixed import resolve_hf_cache_dir
from filing_analyst.index.versions import DEFAULT_DENSE_MODEL, build_embedding_cache_key
from filing_analyst.logging import get_logger
from filing_analyst.settings import Settings, get_settings

logger = get_logger(__name__)

DEFAULT_BATCH_SIZE = 32


class DenseEmbeddingBackend(Protocol):
    """Backend protocol for dense text embedding models."""

    @property
    def model_name(self) -> str:
        """Identifier of the embedding model."""

    @property
    def revision(self) -> str:
        """Resolved model revision used in embedding cache keys."""

    @property
    def dimension(self) -> int:
        """Output vector dimension read directly from the loaded model."""

    def encode(
        self, texts: Sequence[str], *, batch_size: int = DEFAULT_BATCH_SIZE
    ) -> list[list[float]]:
        """Encode a sequence of texts into normalized dense vectors."""


def _resolve_hf_revision(cache_dir: Path, model_name: str) -> str:
    ref_file = cache_dir / f"models--{model_name.replace('/', '--')}" / "refs" / "main"
    if ref_file.is_file():
        rev = ref_file.read_text(encoding="utf-8").strip()
        if rev:
            return rev
    return "default"


def _l2_normalize(vector: Sequence[float]) -> list[float]:
    values = [float(x) for x in vector]
    norm_sq = sum(x * x for x in values)
    if norm_sq <= 0.0:
        return values
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [x * inv_norm for x in values]


class SentenceTransformerBackend:
    """Local sentence-transformers embedding backend reading dimension from the model."""

    def __init__(
        self,
        model_name: str = DEFAULT_DENSE_MODEL,
        *,
        settings: Settings | None = None,
        device: str | None = None,
    ) -> None:
        from sentence_transformers import SentenceTransformer

        hf_cache = resolve_hf_cache_dir(settings)
        hf_cache.mkdir(parents=True, exist_ok=True)

        st_cls: Any = SentenceTransformer
        try:
            model = st_cls(
                model_name,
                cache_folder=str(hf_cache),
                device=device,
                local_files_only=True,
            )
        except OSError:
            model = st_cls(
                model_name,
                cache_folder=str(hf_cache),
                device=device,
                local_files_only=False,
            )

        self._model = model
        self._model_name = model_name
        self._revision = _resolve_hf_revision(hf_cache, model_name)

        dim_getter = getattr(self._model, "get_embedding_dimension", None)
        if not callable(dim_getter):
            dim_getter = getattr(self._model, "get_sentence_embedding_dimension", None)
        raw_dim = dim_getter() if callable(dim_getter) else None
        if isinstance(raw_dim, int) and raw_dim > 0:
            self._dimension = raw_dim
        else:
            probe = self.encode(["dimension probe"], batch_size=1)
            if not probe or not probe[0]:
                raise RuntimeError(
                    f"Unable to determine embedding dimension for model {model_name!r}."
                )
            self._dimension = len(probe[0])

    @property
    def model_name(self) -> str:
        """Configured sentence-transformers model identifier."""
        return self._model_name

    @property
    def revision(self) -> str:
        """Snapshot revision hash read from local HuggingFace refs when present."""
        return self._revision

    @property
    def dimension(self) -> int:
        """Embedding vector size reported by the loaded model."""
        return self._dimension

    def encode(
        self, texts: Sequence[str], *, batch_size: int = DEFAULT_BATCH_SIZE
    ) -> list[list[float]]:
        """Encode texts in batches into normalized float vectors."""
        if not texts:
            return []
        encoded = self._model.encode(
            list(texts),
            batch_size=batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        return [[float(x) for x in row.tolist()] for row in encoded]


class SqliteEmbeddingCache:
    """Compact SQLite-backed embedding vector cache keyed by ``sha256(model + rev + text)``."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dense_embeddings (
                    cache_key TEXT PRIMARY KEY,
                    dim INTEGER NOT NULL,
                    vector BLOB NOT NULL
                )
                """
            )
            conn.commit()

    @property
    def db_path(self) -> Path:
        """Path to the SQLite embedding cache database."""
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)

    def get_many(self, keys: Sequence[str], *, expected_dim: int) -> dict[str, list[float]]:
        """Fetch cached float32 vectors matching ``keys`` and ``expected_dim``."""
        if not keys:
            return {}
        found: dict[str, list[float]] = {}
        with self._connect() as conn:
            for key in keys:
                row = conn.execute(
                    "SELECT dim, vector FROM dense_embeddings WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    continue
                dim, blob = int(row[0]), bytes(row[1])
                if dim != expected_dim:
                    continue
                arr = array("f")
                arr.frombytes(blob)
                if len(arr) != expected_dim:
                    continue
                found[key] = [float(v) for v in arr]
        return found

    def put_many(self, entries: Sequence[tuple[str, int, Sequence[float]]]) -> None:
        """Store ``(cache_key, dim, vector)`` tuples idempotently."""
        if not entries:
            return
        rows = [
            (key, dim, array("f", [float(v) for v in vec]).tobytes()) for key, dim, vec in entries
        ]
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO dense_embeddings (cache_key, dim, vector) VALUES (?, ?, ?)",
                rows,
            )
            conn.commit()


@dataclass(frozen=True, slots=True)
class EmbeddingBatchResult:
    """Output vectors and cache statistics for a dense embedding request."""

    vectors: list[list[float]]
    dimension: int
    cache_hits: int
    computed_count: int


class DenseEmbedder:
    """Batched, cached dense text embedder reading vector size from its backend model."""

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_DENSE_MODEL,
        batch_size: int = DEFAULT_BATCH_SIZE,
        backend: DenseEmbeddingBackend | None = None,
        cache: SqliteEmbeddingCache | None = None,
        settings: Settings | None = None,
    ) -> None:
        if batch_size <= 0:
            raise ValueError(f"batch_size must be > 0, got {batch_size}")
        resolved_settings = settings or get_settings()
        self._batch_size = batch_size
        self._backend = backend or SentenceTransformerBackend(
            model_name=model_name,
            settings=resolved_settings,
        )
        if cache is not None:
            self._cache = cache
        else:
            cache_path = (
                resolved_settings.data_dir / "cache" / "embeddings" / "dense_embeddings.sqlite3"
            )
            self._cache = SqliteEmbeddingCache(cache_path)

    @property
    def model_name(self) -> str:
        """Active embedding model identifier."""
        return self._backend.model_name

    @property
    def revision(self) -> str:
        """Active embedding model revision."""
        return self._backend.revision

    @property
    def dimension(self) -> int:
        """Vector dimensionality read dynamically from the loaded embedding model."""
        return self._backend.dimension

    @property
    def batch_size(self) -> int:
        """Batch size used when encoding cache misses."""
        return self._batch_size

    @property
    def cache(self) -> SqliteEmbeddingCache:
        """Disk cache storing computed dense vectors."""
        return self._cache

    def embed_texts(self, texts: Sequence[str]) -> EmbeddingBatchResult:
        """Embed ``texts`` in batches, reusing cached vectors whenever possible."""
        if not texts:
            return EmbeddingBatchResult(
                vectors=[],
                dimension=self.dimension,
                cache_hits=0,
                computed_count=0,
            )

        keys = [build_embedding_cache_key(self.model_name, self.revision, text) for text in texts]
        unique_keys = list(dict.fromkeys(keys))
        cached_map = self._cache.get_many(unique_keys, expected_dim=self.dimension)

        missing_pairs: list[tuple[str, str]] = []
        seen_missing: set[str] = set()
        for key, text in zip(keys, texts, strict=True):
            if key not in cached_map and key not in seen_missing:
                seen_missing.add(key)
                missing_pairs.append((key, text))

        computed_count = 0
        for start in range(0, len(missing_pairs), self._batch_size):
            batch = missing_pairs[start : start + self._batch_size]
            batch_texts = [text for _, text in batch]
            raw_vectors = self._backend.encode(batch_texts, batch_size=self._batch_size)
            if len(raw_vectors) != len(batch):
                raise RuntimeError(
                    f"Embedder backend returned {len(raw_vectors)} vectors for {len(batch)} texts."
                )

            cache_entries: list[tuple[str, int, Sequence[float]]] = []
            for (key, _), raw_vec in zip(batch, raw_vectors, strict=True):
                if len(raw_vec) != self.dimension:
                    raise ValueError(
                        f"Embedding dimension mismatch: model reported {self.dimension}, "
                        f"encoded vector has length {len(raw_vec)}."
                    )
                normalized = _l2_normalize(raw_vec)
                cached_map[key] = normalized
                cache_entries.append((key, self.dimension, normalized))
            self._cache.put_many(cache_entries)
            computed_count += len(batch)

        vectors = [cached_map[key] for key in keys]
        cache_hits = len(texts) - computed_count
        return EmbeddingBatchResult(
            vectors=vectors,
            dimension=self.dimension,
            cache_hits=cache_hits,
            computed_count=computed_count,
        )

    def embed_query(self, text: str) -> list[float]:
        """Embed one query string into a normalized dense vector."""
        return self.embed_texts([text]).vectors[0]
