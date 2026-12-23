"""Section 9.5 CI and local regression gate comparing candidate run against baseline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class GateCheckResult:
    """Single regression threshold check outcome."""

    metric: str
    baseline_value: float
    candidate_value: float
    delta: float
    threshold_description: str
    passed: bool


@dataclass(frozen=True, slots=True)
class RegressionGateReport:
    """Overall pass/fail outcome across Section 9.5 regression rules."""

    passed: bool
    checks: tuple[GateCheckResult, ...]


def _nested_point(summary: dict[str, Any], *path: str) -> tuple[float, int]:
    cur: Any = summary
    for key in path:
        if not isinstance(cur, dict):
            return 0.0, 0
        cur = cur.get(key)
    if not isinstance(cur, dict):
        return 0.0, 0
    trials = int(cur.get("trials", cur.get("count", 0)) or 0)
    return float(cur.get("point", 0.0) or 0.0), trials


def evaluate_regression_gate(
    *,
    baseline_summary: dict[str, Any],
    candidate_summary: dict[str, Any],
    max_page_hit_10_drop: float = 0.03,
    max_correctness_drop: float = 0.04,
    max_correct_refusal_drop: float = 0.05,
    max_over_refusal_rise: float = 0.04,
    max_p95_latency_rel_increase: float = 0.25,
) -> RegressionGateReport:
    """Evaluate Section 9.5 regression thresholds comparing candidate vs baseline."""
    checks: list[GateCheckResult] = []

    base_ph10, base_ph10_n = _nested_point(baseline_summary, "retrieval", "page_hit_at_10")
    cand_ph10, cand_ph10_n = _nested_point(candidate_summary, "retrieval", "page_hit_at_10")
    if base_ph10_n > 0 and cand_ph10_n > 0:
        delta_ph10 = cand_ph10 - base_ph10
        checks.append(
            GateCheckResult(
                metric="page_hit_at_10",
                baseline_value=base_ph10,
                candidate_value=cand_ph10,
                delta=delta_ph10,
                threshold_description=f"drop <= {max_page_hit_10_drop:.2f}",
                passed=delta_ph10 >= -max_page_hit_10_drop - 1e-12,
            )
        )

    base_num, base_num_n = _nested_point(baseline_summary, "correctness", "numeric")
    cand_num, cand_num_n = _nested_point(candidate_summary, "correctness", "numeric")
    if base_num_n > 0 and cand_num_n > 0:
        delta_num = cand_num - base_num
        checks.append(
            GateCheckResult(
                metric="numeric_correctness",
                baseline_value=base_num,
                candidate_value=cand_num,
                delta=delta_num,
                threshold_description=f"drop <= {max_correctness_drop:.2f}",
                passed=delta_num >= -max_correctness_drop - 1e-12,
            )
        )

    base_cr, base_cr_n = _nested_point(baseline_summary, "refusals", "correct_refusal_rate")
    cand_cr, cand_cr_n = _nested_point(candidate_summary, "refusals", "correct_refusal_rate")
    if base_cr_n > 0 and cand_cr_n > 0:
        delta_cr = cand_cr - base_cr
        checks.append(
            GateCheckResult(
                metric="correct_refusal_rate",
                baseline_value=base_cr,
                candidate_value=cand_cr,
                delta=delta_cr,
                threshold_description=f"drop <= {max_correct_refusal_drop:.2f}",
                passed=delta_cr >= -max_correct_refusal_drop - 1e-12,
            )
        )

    base_or, base_or_n = _nested_point(baseline_summary, "refusals", "over_refusal_rate")
    cand_or, cand_or_n = _nested_point(candidate_summary, "refusals", "over_refusal_rate")
    if base_or_n > 0 and cand_or_n > 0:
        delta_or = cand_or - base_or
        checks.append(
            GateCheckResult(
                metric="over_refusal_rate",
                baseline_value=base_or,
                candidate_value=cand_or,
                delta=delta_or,
                threshold_description=f"rise <= +{max_over_refusal_rise:.2f}",
                passed=delta_or <= max_over_refusal_rise + 1e-12,
            )
        )

    base_lat = baseline_summary.get("latency_ms", {}) or {}
    cand_lat = candidate_summary.get("latency_ms", {}) or {}
    base_p95 = float(base_lat.get("p95", 0.0) or 0.0)
    cand_p95 = float(cand_lat.get("p95", 0.0) or 0.0)
    if base_p95 > 0.0 and int(cand_lat.get("count", 0) or 0) > 0:
        rel_inc = (cand_p95 - base_p95) / base_p95
        checks.append(
            GateCheckResult(
                metric="p95_latency_ms",
                baseline_value=base_p95,
                candidate_value=cand_p95,
                delta=cand_p95 - base_p95,
                threshold_description=f"rel_increase <= +{max_p95_latency_rel_increase * 100:.0f}%",
                passed=rel_inc <= max_p95_latency_rel_increase + 1e-12,
            )
        )

    all_passed = all(c.passed for c in checks)
    return RegressionGateReport(passed=all_passed, checks=tuple(checks))
