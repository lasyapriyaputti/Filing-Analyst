"""Baseline single-prompt answer generator with page-level evidence citations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from filing_analyst.llm.client import LLMClient, LLMMessage, TokenUsage
from filing_analyst.retrieve.hybrid import RetrievedChunk
from filing_analyst.timing import stage_timer

BASELINE_PROMPT_VERSION = "b0_v1"

_SYSTEM_PROMPT = (
    "You are Filing Analyst, a citation-first financial research assistant. "
    "Answer the question ONLY using facts explicitly stated in the provided <evidence> blocks. "
    "Do not use prior knowledge, guesses, or external facts.\n"
    "Rules:\n"
    "1. If the supplied evidence is insufficient to answer the question accurately, set "
    "answer_status='refused', insufficient_evidence=true, citations=[], and explain clearly "
    "which fact is missing.\n"
    "2. Otherwise set answer_status='answered', insufficient_evidence=false, cite supporting "
    "source documents inline with 1-based page numbers like [doc_name, p. X] or "
    "[doc_name, pp. X-Y], and populate citations referencing exact chunk_id, doc_name, "
    "page_start, page_end, and a short verbatim quote from the evidence."
)


class GeneratedCitationSchema(BaseModel):
    """Structured citation returned by the baseline generation prompt."""

    chunk_id: str
    doc_name: str
    page_start: int | None = None
    page_end: int | None = None
    quote: str | None = None


class GeneratedAnswerSchema(BaseModel):
    """Structured JSON answer schema requested from the LLM."""

    answer_status: Literal["answered", "refused"]
    answer: str
    insufficient_evidence: bool = False
    citations: list[GeneratedCitationSchema] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AnswerCitation:
    """Resolved page-level citation grounded to a retrieved chunk."""

    chunk_id: str
    document_id: str
    doc_name: str
    company: str | None
    filing: str
    page_start: int | None
    page_end: int | None
    quote: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize citation for ``query_logs.citations`` JSON storage."""
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "doc_name": self.doc_name,
            "company": self.company,
            "filing": self.filing,
            "page": self.page_start,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "quote": self.quote,
        }


@dataclass(frozen=True, slots=True)
class GenerationResult:
    """Normalized answer generation output, citations, usage, and cost."""

    answer_status: Literal["answered", "refused"]
    refusal_code: str | None
    answer_text: str
    citations: tuple[AnswerCitation, ...]
    model: str
    prompt_version: str
    usage: TokenUsage
    cost_usd: Decimal | None
    cached: bool
    cache_key: str | None
    elapsed_ms: float


def _format_evidence_block(chunk: RetrievedChunk) -> str:
    filing_parts = [part for part in (chunk.form_type, str(chunk.fiscal_year or "")) if part]
    filing_label = " ".join(filing_parts)
    header = (
        f'<evidence rank="{chunk.rank}" chunk_id="{chunk.chunk_id}" '
        f'doc_name="{chunk.doc_name}" company="{chunk.company_name or ""}" '
        f'ticker="{chunk.ticker or ""}" filing="{filing_label}" '
        f'page_start="{chunk.page_start or ""}" page_end="{chunk.page_end or ""}">'
    )
    return f"{header}\n{chunk.text}\n</evidence>"


def build_baseline_messages(
    question: str,
    chunks: Sequence[RetrievedChunk],
) -> list[LLMMessage]:
    """Construct canonical baseline system + user messages for ``question`` and ``chunks``."""
    evidence_sections = "\n\n".join(_format_evidence_block(chunk) for chunk in chunks)
    user_content = f"Evidence:\n{evidence_sections}\n\nQuestion: {question.strip()}"
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


class BaselineGenerator:
    """Single-prompt answer generator backed by ``LLMClient``."""

    def __init__(
        self,
        llm_client: LLMClient,
        *,
        model: str = "openai/gpt-oss-120b",
        temperature: float = 0.0,
        max_tokens: int = 1024,
        prompt_version: str = BASELINE_PROMPT_VERSION,
    ) -> None:
        self._llm_client = llm_client
        self._model = model
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._prompt_version = prompt_version

    @property
    def model(self) -> str:
        """Configured generation model identifier."""
        return self._model

    @property
    def prompt_version(self) -> str:
        """Prompt template version tag."""
        return self._prompt_version

    def generate(self, question: str, chunks: Sequence[RetrievedChunk]) -> GenerationResult:
        """Generate an evidence-grounded answer with page-level citations."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise ValueError("Question must not be empty.")

        with stage_timer("generation") as timer:
            if not chunks:
                return GenerationResult(
                    answer_status="refused",
                    refusal_code="NO_EVIDENCE",
                    answer_text=(
                        "Insufficient evidence: no relevant filing chunks were retrieved "
                        "to answer this question."
                    ),
                    citations=(),
                    model=self._model,
                    prompt_version=self._prompt_version,
                    usage=TokenUsage(input_tokens=0, output_tokens=0),
                    cost_usd=Decimal("0"),
                    cached=False,
                    cache_key=None,
                    elapsed_ms=timer.elapsed_ms,
                )

            messages = build_baseline_messages(cleaned_question, chunks)
            response = self._llm_client.complete(
                messages=messages,
                model=self._model,
                schema=GeneratedAnswerSchema,
                temperature=self._temperature,
                max_tokens=self._max_tokens,
            )

            parsed = response.parsed
            if parsed is None:
                parsed = GeneratedAnswerSchema.model_validate_json(response.text)

            chunks_by_id = {chunk.chunk_id: chunk for chunk in chunks}
            resolved_citations: list[AnswerCitation] = []
            seen_citation_ids: set[str] = set()

            for raw_cit in parsed.citations:
                src = chunks_by_id.get(raw_cit.chunk_id)
                if src is None or src.chunk_id in seen_citation_ids:
                    continue
                seen_citation_ids.add(src.chunk_id)
                filing_desc = " ".join(
                    p for p in (src.form_type, str(src.fiscal_year) if src.fiscal_year else "") if p
                )
                resolved_citations.append(
                    AnswerCitation(
                        chunk_id=src.chunk_id,
                        document_id=src.document_id,
                        doc_name=src.doc_name,
                        company=src.company_name,
                        filing=filing_desc,
                        page_start=src.page_start,
                        page_end=src.page_end,
                        quote=raw_cit.quote,
                    )
                )

            if parsed.insufficient_evidence or parsed.answer_status == "refused":
                status: Literal["answered", "refused"] = "refused"
                refusal_code: str | None = "INSUFFICIENT_EVIDENCE"
            else:
                status = "answered"
                refusal_code = None

        return GenerationResult(
            answer_status=status,
            refusal_code=refusal_code,
            answer_text=parsed.answer.strip(),
            citations=tuple(resolved_citations),
            model=response.model,
            prompt_version=self._prompt_version,
            usage=response.usage,
            cost_usd=response.cost_usd,
            cached=response.cached,
            cache_key=response.cache_key,
            elapsed_ms=timer.elapsed_ms,
        )
