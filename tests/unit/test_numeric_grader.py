"""Unit tests for deterministic numeric answer extraction and grading (T-3.2)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from filing_analyst.evaluate.metrics_answer import (
    extract_numeric_quantities,
    grade_numeric_answer,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected_val", "expected_unit"),
    [
        ("$1,577.00", Decimal("1577.00"), "USD"),
        ("($1,577.00)", Decimal("-1577.00"), "USD"),
        ("-$450 million", Decimal("-450000000"), "USD"),
        ("1.5 billion USD", Decimal("1500000000"), "USD"),
        ("42.3%", Decimal("42.3"), "%"),
        ("(12.5%)", Decimal("-12.5"), "%"),
        ("50 bps", Decimal("0.50"), "%"),
        ("-0.02", Decimal("-0.02"), None),
    ],
)
def test_extract_numeric_quantities_formats(
    text: str,
    expected_val: Decimal,
    expected_unit: str | None,
) -> None:
    parsed = extract_numeric_quantities(text)
    assert len(parsed) == 1
    assert parsed[0].normalized_value == expected_val
    assert parsed[0].unit == expected_unit


@pytest.mark.unit
@pytest.mark.parametrize(
    ("gold", "system", "gold_numeric", "gold_unit", "expected_scale", "expected_verdict"),
    [
        # Scale differences
        ("$1.5 billion", "$1,500 million", None, "USD", Decimal("1"), "correct"),
        ("$1.50B", "1,500,000,000 USD", None, "USD", Decimal("1"), "correct"),
        ("$1.5 million", "$1.5 billion", None, "USD", Decimal("1"), "incorrect"),
        ("$1,577", "$1,577,000", Decimal("1577"), "USD", Decimal("1"), "incorrect"),
        ("$1577.00", "$1.577 billion", Decimal("1577.00"), "USD", Decimal("1000000"), "correct"),
        # Signs
        ("-$120.50 million", "($120.5 million)", None, "USD", Decimal("1"), "correct"),
        ("12.5%", "-12.5%", Decimal("12.5"), "%", Decimal("1"), "incorrect"),
        ("-4.2%", "(4.2%)", Decimal("-4.2"), "%", Decimal("1"), "correct"),
        ("+$400", "-$400", Decimal("400"), "USD", Decimal("1"), "incorrect"),
        # Rounding, precision, and 0.5% relative tolerance
        ("$1,000", "$1,005", Decimal("1000"), "USD", Decimal("1"), "correct"),
        ("$1,000", "$1,006", Decimal("1000"), "USD", Decimal("1"), "incorrect"),
        ("1.9%", "1.94%", Decimal("1.9"), "%", Decimal("1"), "correct"),
        ("1.9%", "1.96%", Decimal("1.9"), "%", Decimal("1"), "incorrect"),
        # Units and formatting
        ("19.5%", "19.5 percent", Decimal("19.5"), "%", Decimal("1"), "correct"),
        ("0.50%", "50 bps", Decimal("0.50"), "%", Decimal("1"), "correct"),
        ("19.5%", "$19.5", Decimal("19.5"), "%", Decimal("1"), "incorrect"),
        ("19.5%", "19.5", Decimal("19.5"), "%", Decimal("1"), "incorrect"),
        # Citations / fiscal year noise ignored around actual value
        (
            "$34.2 billion",
            "In FY2022 [3M_2022_10K, p. 45], 3M reported net sales of $34.20B.",
            None,
            "USD",
            Decimal("1"),
            "correct",
        ),
        # Zero values
        ("0.0%", "0%", Decimal("0.0"), "%", Decimal("1"), "correct"),
        ("0.0%", "0.2%", Decimal("0.0"), "%", Decimal("1"), "incorrect"),
    ],
)
def test_grade_numeric_answer_cases(
    gold: str,
    system: str,
    gold_numeric: Decimal | None,
    gold_unit: str | None,
    expected_scale: Decimal,
    expected_verdict: str,
) -> None:
    res = grade_numeric_answer(
        gold_answer=gold,
        system_answer=system,
        gold_numeric=gold_numeric,
        gold_unit=gold_unit,
        expected_scale=expected_scale,
    )
    assert res.verdict == expected_verdict


@pytest.mark.unit
def test_grade_numeric_answer_edge_cases() -> None:
    refused = grade_numeric_answer(
        gold_answer="$100",
        system_answer="$100",
        gold_numeric=Decimal("100"),
        gold_unit="USD",
        answer_status="refused",
    )
    assert refused.verdict == "incorrect"

    insufficient_phrase = grade_numeric_answer(
        gold_answer="$100",
        system_answer="Insufficient evidence to determine $100.",
        gold_numeric=Decimal("100"),
        gold_unit="USD",
    )
    assert insufficient_phrase.verdict == "incorrect"

    no_number = grade_numeric_answer(
        gold_answer="$100",
        system_answer="Revenue increased significantly year over year.",
        gold_numeric=Decimal("100"),
        gold_unit="USD",
    )
    assert no_number.verdict == "incorrect"
    assert no_number.matched_quantity is None

    unparseable_gold = grade_numeric_answer(
        gold_answer="N/A",
        system_answer="$100",
    )
    assert unparseable_gold.verdict == "incorrect"
    assert unparseable_gold.gold_quantity is None
