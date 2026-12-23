"""Unit tests for the correctness LLM judge and synthetic calibration/kappa workflow (T-3.2)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from filing_analyst.cli.app import app
from filing_analyst.evaluate.judge import (
    CalibrationError,
    CalibrationSampleItem,
    CorrectnessJudge,
    JudgeVerdict,
    compute_calibration_metrics,
    export_calibration_jsonl,
    grade_answer,
    import_human_labels_jsonl,
    sample_for_calibration,
)
from filing_analyst.llm.cache import InMemoryLlmCache
from filing_analyst.llm.client import (
    LLMClient,
    LLMMessage,
    ProviderResult,
    TokenUsage,
)


class _ScriptedJudgeProvider:
    provider_name = "groq"

    def __init__(self, responses: Sequence[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.recorded_messages: list[list[LLMMessage]] = []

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
        self.recorded_messages.append(list(messages))
        payload = self._responses[len(self.recorded_messages) - 1]
        return ProviderResult(
            text=json.dumps(payload),
            model=model,
            usage=TokenUsage(input_tokens=120, output_tokens=30),
            stop_reason="end_turn",
        )


@pytest.mark.unit
def test_correctness_judge_compares_only_gold_and_system_answer() -> None:
    provider = _ScriptedJudgeProvider(
        [
            {"verdict": "correct", "reason": "Exact conclusion match.", "confidence": 0.96},
            {
                "verdict": "partial",
                "reason": "Mentions margin driver but omits CapEx driver.",
                "confidence": 0.78,
            },
            {
                "verdict": "incorrect",
                "reason": "Directly contradicts gold conclusion.",
                "confidence": 0.95,
            },
        ]
    )
    client = LLMClient(provider, cache=InMemoryLlmCache(), mode="live", provider_name="groq")
    judge = CorrectnessJudge(client, model="openai/gpt-oss-120b")

    res_ok = judge.grade(
        gold_answer="Revenue grew primarily due to Cloud subscription demand.",
        system_answer="Cloud subscription demand drove revenue growth [ADBE_2022_10K, p. 42].",
    )
    assert res_ok.verdict == "correct"
    assert res_ok.confidence == pytest.approx(0.96)
    assert res_ok.method == "judge"

    # Prompt inspected: passes strictly GOLD and SYSTEM ANSWER only (no retrieved evidence).
    sent_user_prompt = str(provider.recorded_messages[0][1]["content"])
    assert sent_user_prompt.startswith("GOLD:\n")
    assert "\n\nSYSTEM ANSWER:\n" in sent_user_prompt
    assert "<evidence" not in sent_user_prompt

    res_partial = judge.grade(
        gold_answer="Free cash flow fell due to lower margins and higher CapEx.",
        system_answer="Free cash flow decreased because operating margins declined.",
    )
    assert res_partial.verdict == "partial"

    res_bad = judge.grade(
        gold_answer="No material restructuring charges were incurred.",
        system_answer="The company incurred $500M in restructuring charges.",
    )
    assert res_bad.verdict == "incorrect"

    empty_res = judge.grade(gold_answer="Yes", system_answer="   ")
    assert empty_res.verdict == "incorrect"
    assert len(provider.recorded_messages) == 3


@pytest.mark.unit
def test_grade_answer_routes_numeric_before_judge() -> None:
    provider = _ScriptedJudgeProvider(
        [{"verdict": "correct", "reason": "Text matches.", "confidence": 0.9}]
    )
    client = LLMClient(provider, cache=InMemoryLlmCache(), mode="live", provider_name="groq")
    judge = CorrectnessJudge(client)

    num_res = grade_answer(
        gold_answer="$1577.00",
        system_answer="$1,577",
        answer_type="numeric",
        gold_numeric=Decimal("1577.00"),
        gold_unit="USD",
        judge=judge,
    )
    assert num_res.method == "numeric"
    assert num_res.verdict == "correct"
    assert len(provider.recorded_messages) == 0

    text_res = grade_answer(
        gold_answer="Yes, capital expenditures increased.",
        system_answer="Capital expenditures rose in FY2022.",
        answer_type="text",
        judge=judge,
    )
    assert text_res.method == "judge"
    assert text_res.verdict == "correct"
    assert len(provider.recorded_messages) == 1

    refused_text = grade_answer(
        gold_answer="Yes.",
        system_answer="Insufficient evidence.",
        answer_type="text",
        answer_status="refused",
        judge=judge,
    )
    assert refused_text.verdict == "incorrect"


@pytest.mark.unit
def test_calibration_sampling_export_import_kappa_and_cli(tmp_path: Path) -> None:
    pool: list[CalibrationSampleItem] = []
    # Build 36 synthetic pool items with 12 disagreement hints.
    for i in range(36):
        verdict: JudgeVerdict = "partial" if i < 12 else ("correct" if i % 2 == 0 else "incorrect")
        pool.append(
            CalibrationSampleItem(
                item_id=f"item_{i:02d}",
                question=f"Question {i}",
                gold_answer=f"Gold {i}",
                system_answer=f"System {i}",
                judge_verdict=verdict,
                judge_reason="synthetic reason",
                judge_confidence=0.85,
                disagreement_hint=(i < 12),
            )
        )

    sampled = sample_for_calibration(pool, sample_size=30, min_disagreement_target=10, seed=42)
    assert len(sampled) == 30
    assert sum(1 for item in sampled if item.disagreement_hint) >= 10
    # Deterministic across repeated runs with same seed.
    sampled_again = sample_for_calibration(
        pool,
        sample_size=30,
        min_disagreement_target=10,
        seed=42,
    )
    assert [it.item_id for it in sampled] == [it.item_id for it in sampled_again]

    # Enforce >= 30 human-labelled items requirement.
    too_few = [
        CalibrationSampleItem(
            item_id=f"s_{i}",
            question="q",
            gold_answer="g",
            system_answer="a",
            judge_verdict="correct",
            judge_reason="r",
            judge_confidence=0.9,
            human_label="correct",
        )
        for i in range(29)
    ]
    with pytest.raises(CalibrationError):
        compute_calibration_metrics(too_few, require_min_items=True)

    # Known hand-calculated 30-item confusion matrix:
    # 15 (correct, correct), 10 (incorrect, incorrect), 3 (partial, partial),
    # 2 (partial, incorrect). Agreement = 28/30.
    # Expected chance = (15/30)^2 + (10/30)*(12/30) + (5/30)*(3/30)
    # = 0.25 + 4/30 + 1/60 = 0.40 -> kappa = (28/30 - 0.40) / 0.60 = 8/9.
    annotated: list[CalibrationSampleItem] = []
    pairs: list[tuple[JudgeVerdict, JudgeVerdict]] = (
        [("correct", "correct")] * 15
        + [("incorrect", "incorrect")] * 10
        + [("partial", "partial")] * 3
        + [("partial", "incorrect")] * 2
    )
    for idx, (j_v, h_v) in enumerate(pairs):
        annotated.append(
            CalibrationSampleItem(
                item_id=f"cal_{idx:02d}",
                question=f"Q{idx}",
                gold_answer=f"G{idx}",
                system_answer=f"S{idx}",
                judge_verdict=j_v,
                judge_reason="reason",
                judge_confidence=0.8,
                human_label=h_v,
            )
        )

    report = compute_calibration_metrics(annotated, require_min_items=True)
    assert report.total_items == 30
    assert report.agreement_count == 28
    assert report.disagreement_count == 2
    assert report.percent_agreement == pytest.approx(28 / 30)
    assert report.expected_agreement == pytest.approx(0.40)
    assert report.cohens_kappa == pytest.approx(8.0 / 9.0)
    assert report.passes_min_items is True
    assert report.passes_kappa_target is True

    # Test export/import JSONL + CLI `fa eval calibrate sample` and `score`.
    raw_pool_path = tmp_path / "judge_pool.jsonl"
    export_calibration_jsonl(pool, raw_pool_path)
    sample_out_path = tmp_path / "to_annotate.jsonl"

    runner = CliRunner()
    res_sample = runner.invoke(
        app,
        [
            "eval",
            "calibrate",
            "sample",
            "--input",
            str(raw_pool_path),
            "--output",
            str(sample_out_path),
            "--n",
            "30",
        ],
    )
    assert res_sample.exit_code == 0, res_sample.output
    assert "Exported 30 calibration items" in res_sample.output

    # Unannotated file fails `score` cleanly because 0 human labels exist.
    res_unlabelled = runner.invoke(
        app,
        ["eval", "calibrate", "score", "--input", str(sample_out_path)],
    )
    assert res_unlabelled.exit_code == 1
    assert "at least 30 human-labelled items" in res_unlabelled.output

    # Annotate exported file with synthetic labels and verify CLI `score`.
    annotated_path = tmp_path / "annotated.jsonl"
    export_calibration_jsonl(annotated, annotated_path)
    loaded = import_human_labels_jsonl(annotated_path, require_min_items=True)
    assert len(loaded) == 30

    res_score = runner.invoke(app, ["eval", "calibrate", "score", "--input", str(annotated_path)])
    assert res_score.exit_code == 0, res_score.output
    assert "cohens_kappa=0.8889" in res_score.output
    assert "passes_target=True" in res_score.output
