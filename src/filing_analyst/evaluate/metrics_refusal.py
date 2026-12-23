"""Refusal confusion-matrix metrics and refusal-code accuracy (T-3.4)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

RefusalOutcome = Literal[
    "true_answer",
    "over_refusal",
    "correct_refusal",
    "hallucinated_answer",
    "n/a",
]


@dataclass(frozen=True, slots=True)
class RefusalQuestionInput:
    """Single evaluation question prediction evaluated for refusal behaviour."""

    question_id: str
    answerable: bool
    answer_status: str  # "answered" | "partial" | "refused" | "error"
    expected_refusal_code: str | None = None
    actual_refusal_code: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionRefusalOutcome:
    """Refusal confusion-matrix outcome and code match for one question."""

    question_id: str
    answerable: bool
    answer_status: str
    outcome: RefusalOutcome
    expected_refusal_code: str | None
    actual_refusal_code: str | None
    code_matched: bool | None


@dataclass(frozen=True, slots=True)
class RefusalMetricsSummary:
    """Confusion matrix, refusal rates, and code accuracy summary."""

    total_questions: int
    answerable_total: int
    unanswerable_total: int
    error_count: int
    true_answer_count: int
    over_refusal_count: int
    correct_refusal_count: int
    hallucinated_answer_count: int
    over_refusal_rate: float
    correct_refusal_rate: float
    hallucinated_answer_rate: float
    expected_code_total: int
    code_exact_match_count: int
    code_accuracy: float
    code_accuracy_among_refusals: float
    by_expected_code: dict[str, dict[str, int]]
    per_question: tuple[QuestionRefusalOutcome, ...]


def classify_refusal_outcome(answerable: bool, answer_status: str) -> RefusalOutcome:
    """Classify one prediction into the 2x2 refusal confusion matrix."""
    normalized = answer_status.strip().lower()
    if normalized == "error":
        return "n/a"
    is_refused = normalized == "refused"
    if answerable:
        return "over_refusal" if is_refused else "true_answer"
    return "correct_refusal" if is_refused else "hallucinated_answer"


def evaluate_refusals(items: Sequence[RefusalQuestionInput]) -> RefusalMetricsSummary:
    """Compute refusal confusion matrix rates and refusal-code accuracy."""
    true_answer_count = 0
    over_refusal_count = 0
    correct_refusal_count = 0
    hallucinated_answer_count = 0
    error_count = 0

    expected_code_total = 0
    code_exact_match_count = 0
    refused_with_expected_code = 0

    by_expected_code: dict[str, dict[str, int]] = {}
    per_question: list[QuestionRefusalOutcome] = []

    for item in items:
        outcome = classify_refusal_outcome(item.answerable, item.answer_status)
        if outcome == "n/a":
            error_count += 1
        elif outcome == "true_answer":
            true_answer_count += 1
        elif outcome == "over_refusal":
            over_refusal_count += 1
        elif outcome == "correct_refusal":
            correct_refusal_count += 1
        else:
            hallucinated_answer_count += 1

        code_matched: bool | None = None
        if not item.answerable and item.expected_refusal_code:
            exp_code = item.expected_refusal_code.strip()
            bucket = by_expected_code.setdefault(
                exp_code,
                {"total": 0, "correct_refusal": 0, "hallucinated": 0, "code_match": 0, "error": 0},
            )
            bucket["total"] += 1

            if outcome == "n/a":
                bucket["error"] += 1
            else:
                expected_code_total += 1
                actual_code = item.actual_refusal_code.strip() if item.actual_refusal_code else None
                if outcome == "correct_refusal":
                    bucket["correct_refusal"] += 1
                    refused_with_expected_code += 1
                    code_matched = actual_code == exp_code
                    if code_matched:
                        code_exact_match_count += 1
                        bucket["code_match"] += 1
                else:
                    bucket["hallucinated"] += 1
                    code_matched = False

        per_question.append(
            QuestionRefusalOutcome(
                question_id=item.question_id,
                answerable=item.answerable,
                answer_status=item.answer_status,
                outcome=outcome,
                expected_refusal_code=item.expected_refusal_code,
                actual_refusal_code=item.actual_refusal_code,
                code_matched=code_matched,
            )
        )

    answerable_total = true_answer_count + over_refusal_count
    unanswerable_total = correct_refusal_count + hallucinated_answer_count

    return RefusalMetricsSummary(
        total_questions=len(items),
        answerable_total=answerable_total,
        unanswerable_total=unanswerable_total,
        error_count=error_count,
        true_answer_count=true_answer_count,
        over_refusal_count=over_refusal_count,
        correct_refusal_count=correct_refusal_count,
        hallucinated_answer_count=hallucinated_answer_count,
        over_refusal_rate=(over_refusal_count / answerable_total) if answerable_total else 0.0,
        correct_refusal_rate=(
            (correct_refusal_count / unanswerable_total) if unanswerable_total else 0.0
        ),
        hallucinated_answer_rate=(
            (hallucinated_answer_count / unanswerable_total) if unanswerable_total else 0.0
        ),
        expected_code_total=expected_code_total,
        code_exact_match_count=code_exact_match_count,
        code_accuracy=(
            (code_exact_match_count / expected_code_total) if expected_code_total else 0.0
        ),
        code_accuracy_among_refusals=(
            (code_exact_match_count / refused_with_expected_code)
            if refused_with_expected_code
            else 0.0
        ),
        by_expected_code=by_expected_code,
        per_question=tuple(per_question),
    )
