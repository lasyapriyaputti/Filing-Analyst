"""Deterministic retrieval metrics (Recall@K, Page Hit@K, MRR, and per-stage recall)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from filing_analyst.retrieve.hybrid import RetrievedChunk

DEFAULT_K_VALUES: tuple[int, ...] = (5, 10, 20)


@dataclass(frozen=True, slots=True)
class GoldEvidencePage:
    """Single gold evidence reference with 1-based page number."""

    doc_name: str
    page: int | None = None


@dataclass(frozen=True, slots=True)
class RetrievedCandidate:
    """Normalized retrieval candidate used by deterministic retrieval metrics."""

    doc_name: str
    page_start: int | None = None
    page_end: int | None = None
    chunk_id: str | None = None
    rank: int | None = None
    score: float | None = None

    def covers_page(self, doc_name: str, page: int) -> bool:
        """Return whether this candidate's document and 1-based page range contain ``page``."""
        if self.doc_name != doc_name or self.page_start is None:
            return False
        end_page = self.page_end if self.page_end is not None else self.page_start
        if end_page < self.page_start:
            return False
        return self.page_start <= page <= end_page


@dataclass(frozen=True, slots=True)
class RetrievalQuestionInput:
    """Single benchmark question's gold evidence and ranked retrieved candidates."""

    question_id: str
    gold_evidence: tuple[GoldEvidencePage, ...] = ()
    candidates: tuple[RetrievedCandidate, ...] = ()
    stage_candidates: Mapping[str, Sequence[RetrievedCandidate]] = field(default_factory=dict)
    excluded: bool = False
    excluded_reason: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionRetrievalMetrics:
    """Per-question retrieval metrics for one benchmark question."""

    question_id: str
    status: str  # "evaluated" | "excluded" | "no_gold"
    excluded_reason: str | None
    gold_doc_count: int
    gold_page_count: int
    doc_recall_at_k: dict[int, float]
    page_hit_at_k: dict[int, float]
    page_recall_at_k: dict[int, float]
    reciprocal_rank: float
    first_hit_rank: int | None


@dataclass(frozen=True, slots=True)
class StageRecallMetrics:
    """Mean recall and MRR achieved at a single retrieval pipeline stage."""

    stage: str
    evaluated_questions: int
    doc_recall: float
    page_hit: float
    page_recall: float
    mrr: float


@dataclass(frozen=True, slots=True)
class RetrievalEvalSummary:
    """Aggregated deterministic retrieval metrics across an evaluation set."""

    total_questions: int
    evaluated_questions: int
    excluded_questions: int
    no_gold_questions: int
    page_evaluated_questions: int
    k_values: tuple[int, ...]
    doc_recall_at_k: dict[int, float]
    page_hit_at_k: dict[int, float]
    page_recall_at_k: dict[int, float]
    mrr: float
    stage_recalls: dict[str, StageRecallMetrics]
    per_question: tuple[QuestionRetrievalMetrics, ...]


def extract_gold_evidence_pages(
    gold_evidence: Sequence[Mapping[str, Any]] | None,
) -> tuple[GoldEvidencePage, ...]:
    """Normalize ``eval_questions.gold_evidence`` JSON entries into unique ``GoldEvidencePage``s."""
    if not gold_evidence:
        return ()

    seen: set[tuple[str, int | None]] = set()
    normalized: list[GoldEvidencePage] = []
    for item in gold_evidence:
        raw_doc = item.get("doc_name")
        if raw_doc is None:
            continue
        doc_name = str(raw_doc).strip()
        if not doc_name:
            continue
        raw_page = item.get("page")
        if raw_page is None:
            raw_page = item.get("page_no")
        page_num = int(raw_page) if raw_page is not None else None
        key = (doc_name, page_num)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(GoldEvidencePage(doc_name=doc_name, page=page_num))
    return tuple(normalized)


def candidates_from_retrieved_chunks(
    chunks: Sequence[RetrievedChunk],
) -> tuple[RetrievedCandidate, ...]:
    """Convert pipeline ``RetrievedChunk`` objects into metric candidates."""
    return tuple(
        RetrievedCandidate(
            chunk_id=chunk.chunk_id,
            doc_name=chunk.doc_name,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            rank=chunk.rank,
            score=chunk.score,
        )
        for chunk in chunks
    )


def _order_candidates(candidates: Sequence[RetrievedCandidate]) -> list[RetrievedCandidate]:
    if not candidates:
        return []

    ranks = [c.rank for c in candidates]
    if all(r is not None for r in ranks) and len({r for r in ranks if r is not None}) == len(ranks):
        return sorted(candidates, key=lambda c: c.rank if c.rank is not None else 0)

    scores = [c.score for c in candidates]
    if any(s is not None for s in scores):
        return sorted(
            candidates,
            key=lambda c: (
                c.rank if c.rank is not None else 0,
                -(c.score if c.score is not None else float("-inf")),
                c.doc_name,
                c.page_start if c.page_start is not None else 0,
                c.page_end if c.page_end is not None else 0,
                c.chunk_id or "",
            ),
        )
    return list(candidates)


def deduplicate_candidates(
    candidates: Sequence[RetrievedCandidate],
) -> list[RetrievedCandidate]:
    """Order deterministically and drop duplicate chunks without changing rank order."""
    ordered = _order_candidates(candidates)
    seen_keys: set[tuple[Any, ...]] = set()
    deduped: list[RetrievedCandidate] = []
    for cand in ordered:
        dedup_key: tuple[Any, ...]
        if cand.chunk_id:
            dedup_key = ("id", cand.chunk_id)
        else:
            dedup_key = ("span", cand.doc_name, cand.page_start, cand.page_end)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        deduped.append(cand)
    return deduped


def _score_candidate_list(
    candidates: Sequence[RetrievedCandidate],
    *,
    gold_docs: set[str],
    gold_pages: set[tuple[str, int]],
    k_values: Sequence[int],
) -> tuple[dict[int, float], dict[int, float], dict[int, float], float, int | None]:
    ordered = _order_candidates(candidates)
    deduped_all = deduplicate_candidates(ordered)

    first_hit_rank: int | None = None
    for idx, cand in enumerate(deduped_all, start=1):
        if gold_pages:
            hit = any(cand.covers_page(doc, page) for doc, page in gold_pages)
        else:
            hit = cand.doc_name in gold_docs
        if hit:
            first_hit_rank = idx
            break

    reciprocal_rank = (1.0 / first_hit_rank) if first_hit_rank is not None else 0.0

    doc_recall_at_k: dict[int, float] = {}
    page_hit_at_k: dict[int, float] = {}
    page_recall_at_k: dict[int, float] = {}

    for k in k_values:
        # Slice to top-k slots first so duplicates never promote ranks > k into @k.
        prefix = deduplicate_candidates(ordered[:k])
        matched_docs = {cand.doc_name for cand in prefix if cand.doc_name in gold_docs}
        doc_recall_at_k[k] = len(matched_docs) / len(gold_docs)

        if gold_pages:
            matched_pages = {
                (doc, page)
                for doc, page in gold_pages
                if any(cand.covers_page(doc, page) for cand in prefix)
            }
            page_hit_at_k[k] = 1.0 if matched_pages else 0.0
            page_recall_at_k[k] = len(matched_pages) / len(gold_pages)

    return doc_recall_at_k, page_hit_at_k, page_recall_at_k, reciprocal_rank, first_hit_rank


def evaluate_retrieval(
    items: Sequence[RetrievalQuestionInput],
    *,
    k_values: Sequence[int] = DEFAULT_K_VALUES,
) -> RetrievalEvalSummary:
    """Compute retrieval metrics (Doc Recall@K, Page Hit/Recall@K, MRR, and stage recall)."""
    cleaned_ks = tuple(sorted({int(k) for k in k_values}))
    if not cleaned_ks or any(k < 1 for k in cleaned_ks):
        raise ValueError(f"k_values must contain positive integers, got {k_values!r}")

    per_question: list[QuestionRetrievalMetrics] = []
    evaluated_count = 0
    excluded_count = 0
    no_gold_count = 0
    page_evaluated_count = 0

    doc_sums = {k: 0.0 for k in cleaned_ks}
    page_hit_sums = {k: 0.0 for k in cleaned_ks}
    page_recall_sums = {k: 0.0 for k in cleaned_ks}
    rr_sum = 0.0

    stage_names: list[str] = []
    stage_doc_sums: dict[str, float] = {}
    stage_page_hit_sums: dict[str, float] = {}
    stage_page_recall_sums: dict[str, float] = {}
    stage_rr_sums: dict[str, float] = {}
    stage_counts: dict[str, int] = {}
    stage_page_counts: dict[str, int] = {}

    for item in items:
        gold_docs = {ev.doc_name for ev in item.gold_evidence if ev.doc_name}
        gold_pages = {
            (ev.doc_name, ev.page)
            for ev in item.gold_evidence
            if ev.doc_name and ev.page is not None
        }

        if item.excluded:
            excluded_count += 1
            per_question.append(
                QuestionRetrievalMetrics(
                    question_id=item.question_id,
                    status="excluded",
                    excluded_reason=item.excluded_reason,
                    gold_doc_count=len(gold_docs),
                    gold_page_count=len(gold_pages),
                    doc_recall_at_k={},
                    page_hit_at_k={},
                    page_recall_at_k={},
                    reciprocal_rank=0.0,
                    first_hit_rank=None,
                )
            )
            continue

        if not gold_docs:
            no_gold_count += 1
            per_question.append(
                QuestionRetrievalMetrics(
                    question_id=item.question_id,
                    status="no_gold",
                    excluded_reason=None,
                    gold_doc_count=0,
                    gold_page_count=0,
                    doc_recall_at_k={},
                    page_hit_at_k={},
                    page_recall_at_k={},
                    reciprocal_rank=0.0,
                    first_hit_rank=None,
                )
            )
            continue

        evaluated_count += 1
        doc_rec_k, page_hit_k, page_rec_k, rr, first_hit = _score_candidate_list(
            item.candidates,
            gold_docs=gold_docs,
            gold_pages=gold_pages,
            k_values=cleaned_ks,
        )
        for k in cleaned_ks:
            doc_sums[k] += doc_rec_k[k]
        if gold_pages:
            page_evaluated_count += 1
            for k in cleaned_ks:
                page_hit_sums[k] += page_hit_k[k]
                page_recall_sums[k] += page_rec_k[k]
        rr_sum += rr

        per_question.append(
            QuestionRetrievalMetrics(
                question_id=item.question_id,
                status="evaluated",
                excluded_reason=None,
                gold_doc_count=len(gold_docs),
                gold_page_count=len(gold_pages),
                doc_recall_at_k=doc_rec_k,
                page_hit_at_k=page_hit_k,
                page_recall_at_k=page_rec_k,
                reciprocal_rank=rr,
                first_hit_rank=first_hit,
            )
        )

        for stage_name, stage_cands in item.stage_candidates.items():
            if stage_name not in stage_counts:
                stage_names.append(stage_name)
                stage_counts[stage_name] = 0
                stage_page_counts[stage_name] = 0
                stage_doc_sums[stage_name] = 0.0
                stage_page_hit_sums[stage_name] = 0.0
                stage_page_recall_sums[stage_name] = 0.0
                stage_rr_sums[stage_name] = 0.0

            stage_k = max(len(stage_cands), 1)
            s_doc, s_hit, s_rec, s_rr, _ = _score_candidate_list(
                stage_cands,
                gold_docs=gold_docs,
                gold_pages=gold_pages,
                k_values=(stage_k,),
            )
            stage_counts[stage_name] += 1
            stage_doc_sums[stage_name] += s_doc[stage_k]
            stage_rr_sums[stage_name] += s_rr
            if gold_pages:
                stage_page_counts[stage_name] += 1
                stage_page_hit_sums[stage_name] += s_hit[stage_k]
                stage_page_recall_sums[stage_name] += s_rec[stage_k]

    doc_recall_mean = (
        {k: doc_sums[k] / evaluated_count for k in cleaned_ks} if evaluated_count else {}
    )
    page_hit_mean = (
        {k: page_hit_sums[k] / page_evaluated_count for k in cleaned_ks}
        if page_evaluated_count
        else {}
    )
    page_recall_mean = (
        {k: page_recall_sums[k] / page_evaluated_count for k in cleaned_ks}
        if page_evaluated_count
        else {}
    )
    mrr_mean = (rr_sum / evaluated_count) if evaluated_count else 0.0

    stage_recalls: dict[str, StageRecallMetrics] = {}
    for stage_name in stage_names:
        cnt = stage_counts[stage_name]
        p_cnt = stage_page_counts[stage_name]
        stage_recalls[stage_name] = StageRecallMetrics(
            stage=stage_name,
            evaluated_questions=cnt,
            doc_recall=stage_doc_sums[stage_name] / cnt,
            page_hit=(stage_page_hit_sums[stage_name] / p_cnt) if p_cnt else 0.0,
            page_recall=(stage_page_recall_sums[stage_name] / p_cnt) if p_cnt else 0.0,
            mrr=stage_rr_sums[stage_name] / cnt,
        )

    return RetrievalEvalSummary(
        total_questions=len(items),
        evaluated_questions=evaluated_count,
        excluded_questions=excluded_count,
        no_gold_questions=no_gold_count,
        page_evaluated_questions=page_evaluated_count,
        k_values=cleaned_ks,
        doc_recall_at_k=doc_recall_mean,
        page_hit_at_k=page_hit_mean,
        page_recall_at_k=page_recall_mean,
        mrr=mrr_mean,
        stage_recalls=stage_recalls,
        per_question=tuple(per_question),
    )
