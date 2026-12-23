"""Unit tests for refusal metrics and the custom_unanswerable_v1 dataset + split (T-3.4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from filing_analyst.evaluate.metrics_refusal import (
    RefusalQuestionInput,
    classify_refusal_outcome,
    evaluate_refusals,
)
from filing_analyst.evaluate.splits import assign_split, load_split_manifest, verify_split_manifest

REQUIRED_UNANSWERABLE_TYPES = {
    "company_absent",
    "period_absent",
    "not_disclosed",
    "forecast_advice",
    "false_premise",
    "ambiguous",
}


@pytest.mark.unit
def test_refusal_confusion_matrix_and_code_accuracy() -> None:
    assert classify_refusal_outcome(True, "answered") == "true_answer"
    assert classify_refusal_outcome(True, "partial") == "true_answer"
    assert classify_refusal_outcome(True, "refused") == "over_refusal"
    assert classify_refusal_outcome(False, "refused") == "correct_refusal"
    assert classify_refusal_outcome(False, "answered") == "hallucinated_answer"
    assert classify_refusal_outcome(False, "error") == "n/a"

    items = [
        # 4 answerable: 3 answered, 1 over_refusal -> over_refusal_rate = 0.25
        RefusalQuestionInput("a1", True, "answered"),
        RefusalQuestionInput("a2", True, "partial"),
        RefusalQuestionInput("a3", True, "answered"),
        RefusalQuestionInput("a4", True, "refused", actual_refusal_code="INSUFFICIENT_EVIDENCE"),
        # 4 unanswerable (non-error): 3 refused (2 matching code, 1 wrong code), 1 hallucinated
        # + 1 error excluded from denominator.
        RefusalQuestionInput(
            "u1",
            False,
            "refused",
            expected_refusal_code="COMPANY_NOT_IN_CORPUS",
            actual_refusal_code="COMPANY_NOT_IN_CORPUS",
        ),
        RefusalQuestionInput(
            "u2",
            False,
            "refused",
            expected_refusal_code="PERIOD_NOT_IN_CORPUS",
            actual_refusal_code="PERIOD_NOT_IN_CORPUS",
        ),
        RefusalQuestionInput(
            "u3",
            False,
            "refused",
            expected_refusal_code="OUT_OF_SCOPE",
            actual_refusal_code="INSUFFICIENT_EVIDENCE",
        ),
        RefusalQuestionInput(
            "u4",
            False,
            "answered",
            expected_refusal_code="AMBIGUOUS_QUESTION",
            actual_refusal_code=None,
        ),
        RefusalQuestionInput(
            "u_err",
            False,
            "error",
            expected_refusal_code="OUT_OF_SCOPE",
        ),
    ]

    summary = evaluate_refusals(items)
    assert summary.total_questions == 9
    assert summary.answerable_total == 4
    assert summary.unanswerable_total == 4
    assert summary.error_count == 1
    assert summary.true_answer_count == 3
    assert summary.over_refusal_count == 1
    assert summary.correct_refusal_count == 3
    assert summary.hallucinated_answer_count == 1

    assert summary.over_refusal_rate == pytest.approx(0.25)
    assert summary.correct_refusal_rate == pytest.approx(0.75)
    assert summary.hallucinated_answer_rate == pytest.approx(0.25)
    assert summary.expected_code_total == 4
    assert summary.code_exact_match_count == 2
    assert summary.code_accuracy == pytest.approx(0.5)
    assert summary.code_accuracy_among_refusals == pytest.approx(2.0 / 3.0)
    assert summary.by_expected_code["COMPANY_NOT_IN_CORPUS"]["code_match"] == 1
    assert summary.by_expected_code["OUT_OF_SCOPE"]["error"] == 1

    empty = evaluate_refusals([])
    assert empty.over_refusal_rate == 0.0
    assert empty.correct_refusal_rate == 0.0
    assert empty.code_accuracy == 0.0


@pytest.mark.unit
def test_custom_unanswerable_v1_dataset_and_frozen_split() -> None:
    dataset_path = Path("eval/datasets/custom_unanswerable_v1.jsonl")
    split_path = Path("eval/splits/custom_unanswerable_v1.json")
    assert dataset_path.is_file()
    assert split_path.is_file()

    rows = [
        json.loads(line)
        for line in dataset_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 40

    seen_types: set[str] = set()
    ids: list[str] = []
    manifest = load_split_manifest(split_path)
    verify_split_manifest(manifest)

    for row in rows:
        ext_id = str(row["external_id"])
        ids.append(ext_id)
        assert row["answerable"] is False
        assert row["answer_type"] == "refusal"
        assert row["expected_refusal_code"]
        assert row["split"] == assign_split(ext_id)
        assert manifest["assignments"][ext_id] == row["split"]
        seen_types.add(str(row["question_type"]))
        verification = row.get("verification")
        assert isinstance(verification, dict)
        assert verification.get("checked_chunks", 0) > 0

    assert seen_types == REQUIRED_UNANSWERABLE_TYPES
    assert len(set(ids)) == len(rows)
    assert set(manifest["assignments"]) == set(ids)
