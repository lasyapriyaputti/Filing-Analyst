"""Typed YAML pipeline configuration loader and SHA-256 config registration."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from filing_analyst.db.models import PipelineConfig
from filing_analyst.llm.cache import canonical_json
from filing_analyst.settings import Settings, get_settings

DEFAULT_BASELINE_CONFIG_PATH = Path("configs/pipelines/b0_groq.yaml")
DEFAULT_HISTORICAL_ANTHROPIC_B0_CONFIG_PATH = Path("configs/pipelines/b0_baseline.yaml")


class ParserConfig(BaseModel):
    """Document parser settings stored inside a pipeline YAML config."""

    model_config = ConfigDict(extra="forbid")

    name: str = "pymupdf_baseline"
    ocr: bool = False
    table_structure: bool = False


class ChunkerConfig(BaseModel):
    """Chunker settings stored inside a pipeline YAML config."""

    model_config = ConfigDict(extra="forbid")

    name: str = "fixed_c0"
    chunk_size_tokens: int = Field(default=512, ge=1)
    overlap_tokens: int = Field(default=64, ge=0)
    context_header: bool = False


class EmbeddingConfig(BaseModel):
    """Embedding model settings stored inside a pipeline YAML config."""

    model_config = ConfigDict(extra="forbid")

    model: str = "BAAI/bge-base-en-v1.5"
    batch_size: int = Field(default=32, ge=1)


class RetrievalConfig(BaseModel):
    """Retrieval stage settings (baseline B0 supports ``dense_only`` without filters)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["dense_only"] = "dense_only"
    top_k: int = Field(default=5, ge=1)
    use_filters: bool = False


class RerankConfig(BaseModel):
    """Optional reranking configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class GateConfig(BaseModel):
    """Optional sufficiency gate configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class GenerationConfig(BaseModel):
    """Answer generation model and prompt parameters."""

    model_config = ConfigDict(extra="forbid")

    provider: str = "groq"
    model: str = "openai/gpt-oss-120b"
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1)
    prompt_version: str = "b0_v1"


class VerifyConfig(BaseModel):
    """Optional post-generation verification configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class PipelineConfigSpec(BaseModel):
    """Validated pipeline configuration tying experiment behavior to a canonical hash."""

    model_config = ConfigDict(extra="forbid")

    name: str
    index_version: str
    parser: ParserConfig = Field(default_factory=ParserConfig)
    chunker: ChunkerConfig = Field(default_factory=ChunkerConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    rerank: RerankConfig = Field(default_factory=RerankConfig)
    gate: GateConfig = Field(default_factory=GateConfig)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    verify: VerifyConfig = Field(default_factory=VerifyConfig)

    @property
    def config_hash(self) -> str:
        """Return deterministic SHA-256 hex digest of this canonical config payload."""
        encoded = canonical_json(self.model_dump(mode="json")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def load_pipeline_config(
    config_path: Path | None = None,
    *,
    settings: Settings | None = None,
) -> PipelineConfigSpec:
    """Load and validate a YAML pipeline configuration file."""
    resolved_path = config_path
    if resolved_path is None:
        resolved_settings = settings or get_settings()
        default_name = resolved_settings.default_pipeline.strip() or "b0_baseline"
        candidate = Path("configs/pipelines") / f"{default_name}.yaml"
        resolved_path = candidate if candidate.is_file() else DEFAULT_BASELINE_CONFIG_PATH

    if not resolved_path.is_file():
        raise FileNotFoundError(f"Pipeline config file does not exist: {resolved_path}")

    raw = yaml.safe_load(resolved_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected mapping root in pipeline config: {resolved_path}")
    return PipelineConfigSpec.model_validate(raw)


def ensure_pipeline_config_record(
    session: Session,
    spec: PipelineConfigSpec,
    *,
    git_sha: str | None = None,
) -> PipelineConfig:
    """Persist or return the ``pipeline_configs`` ORM record for ``spec.config_hash``."""
    config_hash = spec.config_hash.lower()
    stmt = select(PipelineConfig).where(PipelineConfig.config_hash == config_hash)
    existing = session.scalar(stmt)
    if existing is not None:
        return existing

    record = PipelineConfig(
        id=str(uuid4()),
        name=spec.name,
        config=spec.model_dump(mode="json"),
        config_hash=config_hash,
        git_sha=git_sha,
    )
    session.add(record)
    session.flush()
    return record
