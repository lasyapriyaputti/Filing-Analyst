"""Dense embedding generation, versioning, and Qdrant vector store indexing."""

from filing_analyst.index.embedder import (
    DEFAULT_BATCH_SIZE,
    DenseEmbedder,
    DenseEmbeddingBackend,
    EmbeddingBatchResult,
    SentenceTransformerBackend,
    SqliteEmbeddingCache,
)
from filing_analyst.index.qdrant_store import (
    PAYLOAD_INDEX_FIELDS,
    ChunkPoint,
    IncompatibleCollectionError,
    QdrantChunkStore,
    ScoredChunkPoint,
)
from filing_analyst.index.versions import (
    BASELINE_INDEX_VERSION,
    DEFAULT_DENSE_MODEL,
    DEFAULT_DENSE_VECTOR_NAME,
    DEFAULT_SPARSE_MODEL,
    DEFAULT_SPARSE_VECTOR_NAME,
    INDEX_COLLECTION_PREFIX,
    KNOWN_INDEX_VERSIONS,
    IncompatibleIndexVersionError,
    IndexVersionSpec,
    build_embedding_cache_key,
    collection_name_for_version,
    resolve_index_spec,
)

__all__ = [
    "BASELINE_INDEX_VERSION",
    "ChunkPoint",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_DENSE_MODEL",
    "DEFAULT_DENSE_VECTOR_NAME",
    "DEFAULT_SPARSE_MODEL",
    "DEFAULT_SPARSE_VECTOR_NAME",
    "DenseEmbedder",
    "DenseEmbeddingBackend",
    "EmbeddingBatchResult",
    "INDEX_COLLECTION_PREFIX",
    "IncompatibleCollectionError",
    "IncompatibleIndexVersionError",
    "IndexVersionSpec",
    "KNOWN_INDEX_VERSIONS",
    "PAYLOAD_INDEX_FIELDS",
    "QdrantChunkStore",
    "ScoredChunkPoint",
    "SentenceTransformerBackend",
    "SqliteEmbeddingCache",
    "build_embedding_cache_key",
    "collection_name_for_version",
    "resolve_index_spec",
]
