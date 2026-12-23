"""Unit tests for statistical helpers (Wilson CI, McNemar, paired bootstrap) and regression gate."""

from __future__ import annotations

import math

import pytest

from filing_analyst.evaluate.gate import evaluate_regression_gate
from filing_analyst.evaluate.stats import (
    mcnemar_test,
    paired_bootstrap,
    percentile,
    wilson_interval,
    wilson_interval_from_rates,
)


def test_wilson_interval_zero_trials_and_boundary_proportions() -> None:
    empty = wilson_interval(0, 0)
    assert empty.point == 0.0
    assert empty.lower == 0.0
    assert empty.upper == 0.0

    zeros = wilson_interval(0, 20)
    assert zeros.point == 0.0
    assert zeros.lower == 0.0
    assert 0.14 < zeros.upper < 0.20

    ones = wilson_interval(20, 20)
    assert ones.point == 1.0
    assert 0.80 < ones.lower < 0.86
    assert ones.upper == 1.0


def test_wilson_interval_hand_verified_estimate_and_validation() -> None:
    # 50/100 at z=1.95996 -> ~[0.4038, 0.5962]
    res = wilson_interval(50, 100)
    assert math.isclose(res.point, 0.5, abs_tol=1e-12)
    assert math.isclose(res.lower, 0.4038, abs_tol=0.002)
    assert math.isclose(res.upper, 0.5962, abs_tol=0.002)
    assert res.to_dict()["trials"] == 100

    from_rates = wilson_interval_from_rates([True, False, True, True])
    assert from_rates == wilson_interval(3, 4)

    with pytest.raises(ValueError):
        wilson_interval(5, 4)
    with pytest.raises(ValueError):
        wilson_interval(-1, 4)


def test_mcnemar_test_discordant_and_symmetric_cases() -> None:
    no_discordant = mcnemar_test([(True, True), (False, False), (True, True)])
    assert no_discordant.discordant_total == 0
    assert no_discordant.statistic == 0.0
    assert no_discordant.exact_p_value == 1.0
    assert no_discordant.significant_at_05 is False

    # 12 improved by B, 1 regressed -> two-sided exact binomial p = 2*(1 + 13)*0.5^13 = 28/8192
    pairs = [(False, True)] * 12 + [(True, False)] * 1 + [(True, True)] * 7
    sig = mcnemar_test(pairs)
    assert sig.only_a_correct == 1
    assert sig.only_b_correct == 12
    assert sig.discordant_total == 13
    assert math.isclose(sig.statistic, (1 - 12) ** 2 / 13.0, abs_tol=1e-12)
    assert math.isclose(sig.exact_p_value, 28.0 / 8192.0, abs_tol=1e-12)
    assert sig.significant_at_05 is True


def test_paired_bootstrap_deterministic_and_bounds() -> None:
    empty = paired_bootstrap([], [])
    assert empty.n_pairs == 0
    assert empty.delta_mean == 0.0

    # Constant +0.25 lift -> zero-variance bootstrap CI collapses to [+0.25, +0.25].
    const = paired_bootstrap([0.5, 0.25, 0.75], [0.75, 0.50, 1.00], n_resamples=500, seed=7)
    assert math.isclose(const.delta_mean, 0.25, abs_tol=1e-12)
    assert math.isclose(const.ci_lower, 0.25, abs_tol=1e-12)
    assert math.isclose(const.ci_upper, 0.25, abs_tol=1e-12)

    a = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    b = [0.2, 0.4, 0.1, 0.6, 0.7, 0.9]
    r1 = paired_bootstrap(a, b, n_resamples=1000, seed=42)
    r2 = paired_bootstrap(a, b, n_resamples=1000, seed=42)
    assert r1 == r2
    assert r1.ci_lower <= r1.delta_mean <= r1.ci_upper
    assert r1.n_pairs == 6

    with pytest.raises(ValueError):
        paired_bootstrap([1.0], [1.0, 2.0])


def test_percentile_interpolation() -> None:
    assert percentile([], 95.0) == 0.0
    assert percentile([42.0], 95.0) == 42.0
    vals = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert math.isclose(percentile(vals, 50.0), 30.0, abs_tol=1e-12)
    assert math.isclose(percentile(vals, 95.0), 48.0, abs_tol=1e-12)


def _summary_fixture(
    *,
    ph10: float = 0.80,
    num: float = 0.70,
    corr_ref: float = 0.90,
    over_ref: float = 0.05,
    p95_ms: float = 1000.0,
) -> dict[str, object]:
    return {
        "retrieval": {"page_hit_at_10": {"point": ph10, "trials": 20}},
        "correctness": {"numeric": {"point": num, "trials": 20}},
        "refusals": {
            "correct_refusal_rate": {"point": corr_ref, "trials": 20},
            "over_refusal_rate": {"point": over_ref, "trials": 20},
        },
        "latency_ms": {"p95": p95_ms, "count": 20},
    }


def test_regression_gate_passes_within_tolerances_and_catches_each_breach() -> None:
    base = _summary_fixture()
    cand_ok = _summary_fixture(ph10=0.78, num=0.67, corr_ref=0.86, over_ref=0.08, p95_ms=1200.0)
    ok_report = evaluate_regression_gate(baseline_summary=base, candidate_summary=cand_ok)
    assert ok_report.passed is True
    assert len(ok_report.checks) == 5

    # Exceeds -3pt page_hit@10 drop threshold (-4pt)
    bad_ph = evaluate_regression_gate(
        baseline_summary=base,
        candidate_summary=_summary_fixture(ph10=0.76),
    )
    assert bad_ph.passed is False
    assert any(c.metric == "page_hit_at_10" and not c.passed for c in bad_ph.checks)

    # Exceeds -4pt numeric correctness threshold (-5pt)
    bad_num = evaluate_regression_gate(
        baseline_summary=base,
        candidate_summary=_summary_fixture(num=0.65),
    )
    assert bad_num.passed is False
    assert any(c.metric == "numeric_correctness" and not c.passed for c in bad_num.checks)

    # Exceeds -5pt correct refusal drop (-6pt)
    bad_cr = evaluate_regression_gate(
        baseline_summary=base,
        candidate_summary=_summary_fixture(corr_ref=0.84),
    )
    assert bad_cr.passed is False
    assert any(c.metric == "correct_refusal_rate" and not c.passed for c in bad_cr.checks)

    # Exceeds +4pt over-refusal rise (+5pt)
    bad_or = evaluate_regression_gate(
        baseline_summary=base,
        candidate_summary=_summary_fixture(over_ref=0.10),
    )
    assert bad_or.passed is False
    assert any(c.metric == "over_refusal_rate" and not c.passed for c in bad_or.checks)

    # Exceeds +25% p95 latency increase (+30%)
    bad_lat = evaluate_regression_gate(
        baseline_summary=base,
        candidate_summary=_summary_fixture(p95_ms=1300.0),
    )
    assert bad_lat.passed is False
    assert any(c.metric == "p95_latency_ms" and not c.passed for c in bad_lat.checks)
