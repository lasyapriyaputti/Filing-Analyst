"""Unit and mutation tests for faithfulness, quote checks, and citation metrics (T-3.3)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel

from filing_analyst.evaluate.metrics_answer import (
    CalculationTrace,
    CitationInput,
    EvidencePassage,
    FaithfulnessEvaluator,
    check_quote_validity,
    compute_citation_precision_recall,
    normalize_for_quote_match,
    select_cited_evidence,
)
from filing_analyst.evaluate.metrics_retrieval import GoldEvidencePage
from filing_analyst.llm.cache import InMemoryLlmCache
from filing_analyst.llm.client import (
    LLMClient,
    LLMMessage,
    ProviderResult,
    TokenUsage,
)


class _ScriptedFaithfulnessProvider:
    provider_name = "groq"

    def __init__(self, payloads: Sequence[dict[str, Any]]) -> None:
        self._payloads = list(payloads)
        self.sent_user_prompts: list[str] = []

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        del schema, tools, temperature, max_tokens
        idx = len(self.sent_user_prompts)
        self.sent_user_prompts.append(str(messages[1]["content"]))
        return ProviderResult(
            text=json.dumps(self._payloads[idx]),
            model=model,
            usage=TokenUsage(input_tokens=200, output_tokens=60),
            stop_reason="end_turn",
        )


def _sample_pool() -> list[EvidencePassage]:
    return [
        EvidencePassage(
            chunk_id="c1",
            doc_name="ORION_2024_10K",
            page_start=10,
            page_end=10,
            text="Consolidated revenue | FY2024 | $1,000 million — net income was $200 million.",
        ),
        EvidencePassage(
            chunk_id="c2",
            doc_name="ORION_2024_10K",
            page_start=11,
            page_end=11,
            text="Long-term debt decreased to $310 million at fiscal year end.",
        ),
    ]


@pytest.mark.unit
def test_fully_supported_answer_and_mutation_with_injected_unsupported_claim() -> None:
    pool = _sample_pool()
    citations = [
        CitationInput(
            chunk_id="c1",
            doc_name="ORION_2024_10K",
            page_start=10,
            page_end=10,
            quote="Consolidated revenue FY2024 $1,000 million - net income was $200 million.",
        )
    ]
    gold = [GoldEvidencePage(doc_name="ORION_2024_10K", page=10)]

    # Step 1: clean, fully supported answer.
    supported_payload = {
        "claims": [
            {
                "text": "FY2024 consolidated revenue was $1,000 million.",
                "verdict": "supported",
                "evidence_ids": ["c1"],
                "reason": "Explicitly stated in c1.",
            },
            {
                "text": "FY2024 net income was $200 million.",
                "verdict": "supported",
                "evidence_ids": ["c1"],
                "reason": "Explicitly stated in c1.",
            },
        ]
    }
    # Step 2 (Mutation): inject an unsupported claim -> flagged unsupported & score drops.
    mutated_payload = {
        "claims": [
            *supported_payload["claims"],
            {
                "text": "Orion Energy also opened three factories in Antarctica in FY2024.",
                "verdict": "unsupported",
                "evidence_ids": [],
                "reason": "Not stated in cited evidence.",
            },
        ]
    }

    provider = _ScriptedFaithfulnessProvider([supported_payload, mutated_payload])
    client = LLMClient(provider, cache=InMemoryLlmCache(), mode="live", provider_name="groq")
    evaluator = FaithfulnessEvaluator(client)

    clean_res = evaluator.evaluate(
        answer_text="Consolidated revenue was $1,000 million and net income was $200 million.",
        citations=citations,
        evidence_pool=pool,
        gold_evidence=gold,
    )
    assert clean_res.total_claims == 2
    assert clean_res.supported_claims == 2
    assert clean_res.unsupported_claims == 0
    assert clean_res.contradicted_claims == 0
    assert clean_res.faithfulness_score == pytest.approx(1.0)
    assert clean_res.uncited_claim_rate == pytest.approx(0.0)
    assert clean_res.quote_check.validity_rate == pytest.approx(1.0)
    assert clean_res.citation_precision == pytest.approx(1.0)
    assert clean_res.citation_recall == pytest.approx(1.0)

    mutated_res = evaluator.evaluate(
        answer_text=(
            "Consolidated revenue was $1,000 million and net income was $200 million. "
            "Orion Energy also opened three factories in Antarctica in FY2024."
        ),
        citations=citations,
        evidence_pool=pool,
        gold_evidence=gold,
    )
    assert mutated_res.total_claims == 3
    assert mutated_res.unsupported_claims == 1
    assert mutated_res.uncited_claims == 1
    assert mutated_res.faithfulness_score == pytest.approx(2.0 / 3.0)
    assert mutated_res.uncited_claim_rate == pytest.approx(1.0 / 3.0)
    assert mutated_res.claims[-1].verdict == "unsupported"
    assert mutated_res.claims[-1].is_cited is False


@pytest.mark.unit
def test_cited_evidence_isolation_contradiction_and_citation_presence_not_proof() -> None:
    pool = _sample_pool()
    # Answer ONLY cites c1 (revenue/net income on page 10), NOT c2 (debt on page 11).
    citations = [
        CitationInput(chunk_id="c1", doc_name="ORION_2024_10K", page_start=10, page_end=10)
    ]

    # Even if judge tries to mark debt claim supported without valid cited id, code rejects it;
    # cited chunk c1 explicitly contradicts $900M revenue and fails to support dividend claim.
    payload = {
        "claims": [
            {
                "text": "FY2024 consolidated revenue was $900 million.",
                "verdict": "contradicted",
                "evidence_ids": ["c1"],
                "reason": "c1 states revenue was $1,000 million.",
            },
            {
                "text": "Dividends doubled in FY2024.",
                "verdict": "unsupported",
                "evidence_ids": ["c1"],
                "reason": "Citation c1 does not mention dividends.",
            },
            {
                "text": "Long-term debt decreased to $310 million.",
                "verdict": "supported",
                "evidence_ids": ["c2"],  # c2 was NOT cited by answer!
                "reason": "Hallucinated uncited lookup.",
            },
        ]
    }
    provider = _ScriptedFaithfulnessProvider([payload])
    client = LLMClient(provider, cache=InMemoryLlmCache(), mode="live", provider_name="groq")
    evaluator = FaithfulnessEvaluator(client)

    res = evaluator.evaluate(
        answer_text=(
            "FY2024 consolidated revenue was $900 million. "
            "Dividends doubled in FY2024. Long-term debt decreased to $310 million."
        ),
        citations=citations,
        evidence_pool=pool,
        gold_evidence=[
            GoldEvidencePage("ORION_2024_10K", 10),
            GoldEvidencePage("ORION_2024_10K", 11),
        ],
    )

    # Confirm uncited passage c2 was NEVER exposed in the faithfulness prompt.
    sent_prompt = provider.sent_user_prompts[0]
    cited_section = sent_prompt.split("\n\nCALCULATIONS:", 1)[0]
    assert 'evidence_id="c1"' in cited_section
    assert 'evidence_id="c2"' not in cited_section
    assert "$310 million" not in cited_section

    assert res.contradicted_claims == 1
    assert res.unsupported_claims == 2
    assert res.supported_claims == 0
    assert res.faithfulness_score == pytest.approx(0.0)
    # Claim 2 cited c1 yet stayed unsupported; Claim 3 referenced uncited c2 -> uncited.
    assert res.claims[1].is_cited is True
    assert res.claims[1].verdict == "unsupported"
    assert res.claims[2].is_cited is False
    assert res.claims[2].verdict == "unsupported"
    assert res.uncited_claim_rate == pytest.approx(1.0 / 3.0)
    assert res.citation_precision == pytest.approx(1.0)
    assert res.citation_recall == pytest.approx(0.5)


@pytest.mark.unit
def test_computed_claim_decimal_reproduction_and_mismatch_guards() -> None:
    pool = _sample_pool()
    citations = [
        CitationInput(chunk_id="c1", doc_name="ORION_2024_10K", page_start=10, page_end=10)
    ]

    calc_ok = CalculationTrace(
        calc_id="calc_margin_ok",
        operation="margin",
        operands=(Decimal("200"), Decimal("1000")),
        reported_result=Decimal("0.20"),
        input_evidence_ids=("c1",),
    )
    calc_bad_math = CalculationTrace(
        calc_id="calc_margin_bad",
        operation="margin",
        operands=(Decimal("200"), Decimal("1000")),
        reported_result=Decimal("0.35"),
        input_evidence_ids=("c1",),
    )
    calc_uncited_inputs = CalculationTrace(
        calc_id="calc_uncited",
        operation="pct_change",
        operands=(Decimal("100"), Decimal("120")),
        reported_result=Decimal("0.20"),
        input_evidence_ids=("c2",),  # c2 not in cited_evidence_ids
    )

    payload = {
        "claims": [
            {
                "text": "Net profit margin was 20%.",
                "verdict": "supported",
                "evidence_ids": ["c1"],
                "calculation_id": "calc_margin_ok",
                "reason": "200 / 1000 = 0.20.",
            },
            {
                "text": "Net profit margin was 35%.",
                "verdict": "supported",  # judge tricked -> code guard catches wrong Decimal math!
                "evidence_ids": ["c1"],
                "calculation_id": "calc_margin_bad",
                "reason": "Claimed by model.",
            },
            {
                "text": "Metric increased 20% YoY.",
                "verdict": "supported",
                "evidence_ids": [],
                "calculation_id": "calc_uncited",
                "reason": "Uncited calculation input.",
            },
        ]
    }
    provider = _ScriptedFaithfulnessProvider([payload])
    client = LLMClient(provider, cache=InMemoryLlmCache(), mode="live", provider_name="groq")
    evaluator = FaithfulnessEvaluator(client)

    res = evaluator.evaluate(
        answer_text="Net margin was 20% (not 35%); growth was 20%.",
        citations=citations,
        evidence_pool=pool,
        calculations=[calc_ok, calc_bad_math, calc_uncited_inputs],
    )
    assert res.claims[0].verdict == "supported"
    assert res.claims[1].verdict == "contradicted"
    assert res.claims[2].verdict == "unsupported"
    assert res.supported_claims == 1
    assert res.faithfulness_score == pytest.approx(1.0 / 3.0)


@pytest.mark.unit
def test_quote_validity_and_citation_precision_recall_edge_cases() -> None:
    pool = _sample_pool()
    cited_map = select_cited_evidence(
        [
            CitationInput(chunk_id="c1", doc_name="ORION_2024_10K", page_start=10, page_end=10),
        ],
        pool,
    )

    assert normalize_for_quote_match("Revenue | $1,000\u2014net") == "revenue $1,000-net"

    # Valid quote vs altered quote vs missing-chunk quote.
    q_res = check_quote_validity(
        [
            CitationInput(
                chunk_id="c1",
                doc_name="ORION_2024_10K",
                page_start=10,
                page_end=10,
                quote="Consolidated revenue FY2024 $1,000 million - net income was $200 million.",
            ),
            CitationInput(
                chunk_id="c1",
                doc_name="ORION_2024_10K",
                page_start=10,
                page_end=10,
                quote="Consolidated revenue FY2024 $1,500 million",  # altered number!
            ),
            CitationInput(
                chunk_id="missing_chunk",
                doc_name="ORION_2024_10K",
                page_start=11,
                page_end=11,
                quote="Long-term debt decreased",
            ),
        ],
        cited_map,
    )
    assert q_res.total_quotes == 3
    assert q_res.valid_quotes == 1
    assert len(q_res.invalid_quotes) == 2
    assert q_res.validity_rate == pytest.approx(1.0 / 3.0)

    # Incorrect citations precision/recall against gold pages [10, 11].
    gold = [GoldEvidencePage("ORION_2024_10K", 10), GoldEvidencePage("ORION_2024_10K", 11)]
    cits = [
        CitationInput(chunk_id="c1", doc_name="ORION_2024_10K", page_start=10, page_end=10),
        CitationInput(chunk_id="c_wrong", doc_name="ORION_2024_10K", page_start=99, page_end=99),
    ]
    pr = compute_citation_precision_recall(cits, gold)
    assert pr.precision == pytest.approx(0.5)
    assert pr.recall == pytest.approx(0.5)

    # Missing citations when gold evidence exists -> precision=0, recall=0.
    empty_pr = compute_citation_precision_recall([], gold)
    assert empty_pr.precision == pytest.approx(0.0)
    assert empty_pr.recall == pytest.approx(0.0)
