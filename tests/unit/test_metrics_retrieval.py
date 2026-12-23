"""Table-driven unit tests for deterministic retrieval metrics (T-3.1)."""

from __future__ import annotations

from typing import Any

import pytest

from filing_analyst.evaluate.metrics_retrieval import (
    GoldEvidencePage,
    RetrievalQuestionInput,
    RetrievedCandidate,
    candidates_from_retrieved_chunks,
    deduplicate_candidates,
    evaluate_retrieval,
    extract_gold_evidence_pages,
)
from filing_analyst.retrieve.hybrid import RetrievedChunk


def _cand(
    doc_name: str,
    page_start: int | None,
    page_end: int | None = None,
    *,
    chunk_id: str | None = None,
    rank: int | None = None,
    score: float | None = None,
) -> RetrievedCandidate:
    return RetrievedCandidate(
        doc_name=doc_name,
        page_start=page_start,
        page_end=page_end,
        chunk_id=chunk_id,
        rank=rank,
        score=score,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    (
        "raw_gold",
        "candidates",
        "expected_doc_rec_1",
        "expected_doc_rec_3",
        "expected_page_hit_1",
        "expected_page_hit_3",
        "expected_page_rec_1",
        "expected_page_rec_3",
        "expected_rr",
    ),
    [
        # 1. Exact page hit at rank 1 for single gold page.
        (
            [{"doc_name": "3M_2018_10K", "page": 45}],
            [
                _cand("3M_2018_10K", 44, 45, chunk_id="c1", rank=1, score=0.9),
                _cand("ADOBE_2022_10K", 10, 11, chunk_id="c2", rank=2, score=0.8),
            ],
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
        ),
        # 2. Same doc but wrong page at rank 1; gold page covered at rank 2 (boundary check).
        (
            [{"doc_name": "3M_2018_10K", "page": 46}],
            [
                _cand("3M_2018_10K", 44, 45, chunk_id="c1", rank=1, score=0.95),
                _cand("3M_2018_10K", 46, 47, chunk_id="c2", rank=2, score=0.85),
            ],
            1.0,
            1.0,
            0.0,
            1.0,
            0.0,
            1.0,
            0.5,
        ),
        # 3. Page number matches on an irrelevant document -> 0.0 everywhere.
        (
            [{"doc_name": "3M_2018_10K", "page": 10}],
            [_cand("ADOBE_2022_10K", 10, 12, chunk_id="c1", rank=1, score=0.9)],
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ),
        # 4. Multiple gold pages across 2 documents: partial coverage at k=1, full at k=3.
        (
            [
                {"doc_name": "AMD_2022_10K", "page": 50},
                {"doc_name": "AMD_2022_10K", "page": 51},
                {"doc_name": "AMD_2015_10K", "page": 20},
            ],
            [
                _cand("AMD_2022_10K", 50, 51, chunk_id="c1", rank=1),
                _cand("BOEING_2022_10K", 5, 6, chunk_id="c2", rank=2),
                _cand("AMD_2015_10K", 19, 20, chunk_id="c3", rank=3),
            ],
            0.5,
            1.0,
            1.0,
            1.0,
            2.0 / 3.0,
            1.0,
            1.0,
        ),
        # 5. Duplicate chunks (by chunk_id AND duplicate spans without id) do not inflate @3.
        (
            [
                {"doc_name": "PEPSICO_2022_10K", "page": 80},
                {"doc_name": "PEPSICO_2022_10K", "page": 81},
            ],
            [
                _cand("PEPSICO_2022_10K", 80, 80, chunk_id="dup", rank=1),
                _cand("PEPSICO_2022_10K", 80, 80, chunk_id="dup", rank=2),
                _cand("PEPSICO_2022_10K", 80, 80, chunk_id=None, rank=3),
                _cand("PEPSICO_2022_10K", 80, 80, chunk_id=None, rank=4),
                _cand("PEPSICO_2022_10K", 81, 81, chunk_id="c2", rank=5),
            ],
            1.0,
            1.0,
            1.0,
            1.0,
            0.5,
            0.5,
            1.0,
        ),
        # 6. Empty retrieval -> 0.0 across all metrics.
        (
            [{"doc_name": "VERIZON_2022_10K", "page": 12}],
            [],
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ),
        # 7. Corrupt / inverted page range (page_end < page_start) and missing page_start ignored.
        (
            [{"doc_name": "VERIZON_2022_10K", "page": 12}],
            [
                _cand("VERIZON_2022_10K", 15, 10, chunk_id="bad_inv", rank=1),
                _cand("VERIZON_2022_10K", None, 12, chunk_id="bad_none", rank=2),
                _cand("VERIZON_2022_10K", 12, None, chunk_id="good_single", rank=3),
            ],
            1.0,
            1.0,
            0.0,
            1.0,
            0.0,
            1.0,
            1.0 / 3.0,
        ),
    ],
)
def test_table_driven_retrieval_metrics(
    raw_gold: list[dict[str, Any]],
    candidates: list[RetrievedCandidate],
    expected_doc_rec_1: float,
    expected_doc_rec_3: float,
    expected_page_hit_1: float,
    expected_page_hit_3: float,
    expected_page_rec_1: float,
    expected_page_rec_3: float,
    expected_rr: float,
) -> None:
    gold = extract_gold_evidence_pages(raw_gold)
    summary = evaluate_retrieval(
        [
            RetrievalQuestionInput(
                question_id="q1",
                gold_evidence=gold,
                candidates=tuple(candidates),
            )
        ],
        k_values=(1, 3),
    )
    assert summary.evaluated_questions == 1
    assert summary.doc_recall_at_k[1] == pytest.approx(expected_doc_rec_1)
    assert summary.doc_recall_at_k[3] == pytest.approx(expected_doc_rec_3)
    assert summary.page_hit_at_k[1] == pytest.approx(expected_page_hit_1)
    assert summary.page_hit_at_k[3] == pytest.approx(expected_page_hit_3)
    assert summary.page_recall_at_k[1] == pytest.approx(expected_page_rec_1)
    assert summary.page_recall_at_k[3] == pytest.approx(expected_page_rec_3)
    assert summary.mrr == pytest.approx(expected_rr)


@pytest.mark.unit
def test_ties_ordering_stage_recall_excluded_and_no_gold() -> None:
    # Score ties broken deterministically by chunk_id / doc_name / page_start.
    tied = [
        _cand("DOC_B", 10, 10, chunk_id="z_id", score=0.75),
        _cand("DOC_A", 5, 5, chunk_id="a_id", score=0.75),
    ]
    deduped = deduplicate_candidates(tied)
    assert [c.chunk_id for c in deduped] == ["a_id", "z_id"]

    # Questions: 1 evaluated (doc + page), 1 doc-only (gold page=None), 1 excluded, 1 no-gold.
    q_eval = RetrievalQuestionInput(
        question_id="eval_with_pages",
        gold_evidence=(GoldEvidencePage("DOC_A", 5), GoldEvidencePage("DOC_A", 6)),
        candidates=tuple(tied),
        stage_candidates={
            "dense": [_cand("DOC_A", 5, 5, chunk_id="a_id", rank=1)],
            "reranked": [
                _cand("DOC_A", 5, 5, chunk_id="a_id", rank=1),
                _cand("DOC_A", 6, 6, chunk_id="b_id", rank=2),
            ],
        },
    )
    q_doc_only = RetrievalQuestionInput(
        question_id="doc_only",
        gold_evidence=(GoldEvidencePage("DOC_B", None),),
        candidates=(_cand("DOC_B", 1, 2, chunk_id="d1", rank=1),),
        stage_candidates={
            "dense": [_cand("OTHER", 1, 1, chunk_id="x", rank=1)],
            "reranked": [_cand("DOC_B", 1, 2, chunk_id="d1", rank=1)],
        },
    )
    q_excluded = RetrievalQuestionInput(
        question_id="excluded_q",
        gold_evidence=(GoldEvidencePage("OUTSIDE_CO", 1),),
        candidates=(_cand("OUTSIDE_CO", 1, 1, chunk_id="x", rank=1),),
        excluded=True,
        excluded_reason="company_not_in_corpus",
    )
    q_no_gold = RetrievalQuestionInput(
        question_id="unanswerable_no_gold",
        gold_evidence=(),
        candidates=(_cand("DOC_A", 1, 1, chunk_id="c1", rank=1),),
    )

    summary = evaluate_retrieval([q_eval, q_doc_only, q_excluded, q_no_gold], k_values=(5,))
    assert summary.total_questions == 4
    assert summary.evaluated_questions == 2
    assert summary.excluded_questions == 1
    assert summary.no_gold_questions == 1
    assert summary.page_evaluated_questions == 1
    # Both eval_with_pages and doc_only hit their doc -> mean doc_recall@5 = 1.0, MRR = 1.0.
    assert summary.doc_recall_at_k[5] == pytest.approx(1.0)
    assert summary.mrr == pytest.approx(1.0)
    # Only q_eval has gold pages (1/2 covered by DOC_A p.5 -> hit=1.0, recall=0.5).
    assert summary.page_hit_at_k[5] == pytest.approx(1.0)
    assert summary.page_recall_at_k[5] == pytest.approx(0.5)

    assert summary.stage_recalls["dense"].doc_recall == pytest.approx(0.5)
    assert summary.stage_recalls["dense"].page_recall == pytest.approx(0.5)
    assert summary.stage_recalls["reranked"].doc_recall == pytest.approx(1.0)
    assert summary.stage_recalls["reranked"].page_recall == pytest.approx(1.0)
    assert [q.status for q in summary.per_question] == [
        "evaluated",
        "evaluated",
        "excluded",
        "no_gold",
    ]
    assert summary.per_question[2].excluded_reason == "company_not_in_corpus"


@pytest.mark.unit
def test_helpers_validation_and_empty_inputs() -> None:
    assert extract_gold_evidence_pages(None) == ()
    assert extract_gold_evidence_pages(
        [
            {"page": 1},
            {"doc_name": "  ", "page": 2},
            {"doc_name": "DOC", "page_no": 4},
            {"doc_name": "DOC", "page": 4},
        ]
    ) == (GoldEvidencePage(doc_name="DOC", page=4),)
    assert deduplicate_candidates([]) == []

    # Preserves insertion order when neither ranks nor scores exist.
    no_scores = [_cand("B", 2), _cand("A", 1)]
    assert [c.doc_name for c in deduplicate_candidates(no_scores)] == ["B", "A"]

    chunk = RetrievedChunk(
        rank=1,
        chunk_id="cid-1",
        score=0.88,
        text="hello",
        embed_text="hello",
        document_id="did-1",
        doc_name="3M_2022_10K",
        collection_id="col-1",
        company_id="comp-1",
        company_name="3M",
        ticker="MMM",
        form_type="10-K",
        fiscal_year=2022,
        fiscal_period="FY",
        page_start=10,
        page_end=11,
        chunk_type="text",
        index_version="idx_v1",
    )
    converted = candidates_from_retrieved_chunks([chunk])
    assert converted == (
        RetrievedCandidate(
            doc_name="3M_2022_10K",
            page_start=10,
            page_end=11,
            chunk_id="cid-1",
            rank=1,
            score=0.88,
        ),
    )

    empty_summary = evaluate_retrieval([], k_values=(5,))
    assert empty_summary.evaluated_questions == 0
    assert empty_summary.doc_recall_at_k == {}
    assert empty_summary.page_hit_at_k == {}
    assert empty_summary.mrr == 0.0

    # Doc-only summary (no page_evaluated_questions) checks doc-only stage branch too.
    doc_only_summary = evaluate_retrieval(
        [
            RetrievalQuestionInput(
                question_id="q",
                gold_evidence=(GoldEvidencePage("DOC", None),),
                candidates=(),
                stage_candidates={"dense": []},
            )
        ],
        k_values=(5,),
    )
    assert doc_only_summary.page_hit_at_k == {}
    assert doc_only_summary.stage_recalls["dense"].page_hit == 0.0

    with pytest.raises(ValueError):
        evaluate_retrieval([], k_values=())
    with pytest.raises(ValueError):
        evaluate_retrieval([], k_values=(0,))
