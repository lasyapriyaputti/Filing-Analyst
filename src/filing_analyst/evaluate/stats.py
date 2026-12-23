"""Statistical inference helpers: Wilson CIs, McNemar test, paired bootstrap, percentiles."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

DEFAULT_BOOTSTRAP_RESAMPLES = 10_000
_Z_95 = 1.959963984540054


@dataclass(frozen=True, slots=True)
class WilsonInterval:
    """Proportion estimate with 95% Wilson score confidence interval."""

    point: float
    lower: float
    upper: float
    successes: int
    trials: int

    def to_dict(self) -> dict[str, float | int]:
        """Serialize for JSON reporting."""
        return {
            "point": self.point,
            "ci_lower": self.lower,
            "ci_upper": self.upper,
            "successes": self.successes,
            "trials": self.trials,
        }


@dataclass(frozen=True, slots=True)
class McNemarResult:
    """Paired binary comparison using McNemar's test (Section 9.4)."""

    only_a_correct: int
    only_b_correct: int
    discordant_total: int
    statistic: float
    exact_p_value: float
    significant_at_05: bool

    def to_dict(self) -> dict[str, float | int | bool]:
        """Serialize for JSON reporting."""
        return {
            "b_only_a": self.only_a_correct,
            "c_only_b": self.only_b_correct,
            "discordant": self.discordant_total,
            "statistic": self.statistic,
            "exact_p_value": self.exact_p_value,
            "significant_at_05": self.significant_at_05,
        }


@dataclass(frozen=True, slots=True)
class PairedBootstrapResult:
    """Paired difference estimate ``mean(B - A)`` with percentile bootstrap CI."""

    mean_a: float
    mean_b: float
    delta_mean: float
    ci_lower: float
    ci_upper: float
    n_pairs: int
    n_resamples: int

    def to_dict(self) -> dict[str, float | int]:
        """Serialize for JSON reporting."""
        return {
            "mean_a": self.mean_a,
            "mean_b": self.mean_b,
            "delta_mean": self.delta_mean,
            "ci_lower": self.ci_lower,
            "ci_upper": self.ci_upper,
            "n_pairs": self.n_pairs,
            "n_resamples": self.n_resamples,
        }


def wilson_interval(
    successes: int,
    trials: int,
    *,
    z: float = _Z_95,
) -> WilsonInterval:
    """Compute the Wilson score confidence interval for a binomial proportion."""
    if trials < 0 or successes < 0 or successes > trials:
        raise ValueError(f"Invalid binomial counts: successes={successes}, trials={trials}")
    if trials == 0:
        return WilsonInterval(point=0.0, lower=0.0, upper=0.0, successes=0, trials=0)

    n = float(trials)
    p = float(successes) / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half_width = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    lower = max(0.0, center - half_width)
    upper = min(1.0, center + half_width)
    return WilsonInterval(
        point=p,
        lower=lower,
        upper=upper,
        successes=successes,
        trials=trials,
    )


def wilson_interval_from_rates(
    outcomes: Sequence[bool | float | int],
    *,
    z: float = _Z_95,
) -> WilsonInterval:
    """Compute a Wilson interval for binary indicator outcomes."""
    trials = len(outcomes)
    successes = sum(1 for val in outcomes if bool(val))
    return wilson_interval(successes, trials, z=z)


def mcnemar_test(pairs: Sequence[tuple[bool, bool]]) -> McNemarResult:
    """Run McNemar's test ``(b - c)^2 / (b + c)`` with exact binomial p-value."""
    b = sum(1 for a_ok, b_ok in pairs if a_ok and not b_ok)
    c = sum(1 for a_ok, b_ok in pairs if not a_ok and b_ok)
    discordant = b + c

    if discordant == 0:
        return McNemarResult(
            only_a_correct=0,
            only_b_correct=0,
            discordant_total=0,
            statistic=0.0,
            exact_p_value=1.0,
            significant_at_05=False,
        )

    statistic = float((b - c) ** 2) / float(discordant)
    k = min(b, c)
    # Exact two-sided binomial p-value under p=0.5.
    tail = sum(math.comb(discordant, i) for i in range(k + 1)) * (0.5**discordant)
    exact_p = min(1.0, 2.0 * tail)
    return McNemarResult(
        only_a_correct=b,
        only_b_correct=c,
        discordant_total=discordant,
        statistic=statistic,
        exact_p_value=exact_p,
        significant_at_05=exact_p < 0.05,
    )


def _splitmix64(state: int) -> tuple[int, int]:
    state = (state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    z = state
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    z = z ^ (z >> 31)
    return state, z


def paired_bootstrap(
    values_a: Sequence[float],
    values_b: Sequence[float],
    *,
    n_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = 42,
    alpha: float = 0.05,
) -> PairedBootstrapResult:
    """Compute paired bootstrap confidence interval for ``mean(B - A)``."""
    if len(values_a) != len(values_b):
        raise ValueError(
            f"Paired bootstrap requires equal lengths, got {len(values_a)} vs {len(values_b)}"
        )
    if n_resamples < 1:
        raise ValueError(f"n_resamples must be >= 1, got {n_resamples}")
    n = len(values_a)
    if n == 0:
        return PairedBootstrapResult(
            mean_a=0.0,
            mean_b=0.0,
            delta_mean=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            n_pairs=0,
            n_resamples=n_resamples,
        )

    mean_a = sum(values_a) / n
    mean_b = sum(values_b) / n
    diffs = [float(b) - float(a) for a, b in zip(values_a, values_b, strict=True)]
    delta_mean = sum(diffs) / n

    if all(d == diffs[0] for d in diffs):
        return PairedBootstrapResult(
            mean_a=mean_a,
            mean_b=mean_b,
            delta_mean=delta_mean,
            ci_lower=delta_mean,
            ci_upper=delta_mean,
            n_pairs=n,
            n_resamples=n_resamples,
        )

    state = seed & 0xFFFFFFFFFFFFFFFF
    boot_means: list[float] = []
    for _ in range(n_resamples):
        total = 0.0
        for _ in range(n):
            state, rnd = _splitmix64(state)
            total += diffs[rnd % n]
        boot_means.append(total / n)

    boot_means.sort()
    low_idx = max(0, min(n_resamples - 1, int(math.floor((alpha / 2.0) * (n_resamples - 1)))))
    high_idx = max(0, min(n_resamples - 1, int(math.ceil((1.0 - alpha / 2.0) * (n_resamples - 1)))))
    return PairedBootstrapResult(
        mean_a=mean_a,
        mean_b=mean_b,
        delta_mean=delta_mean,
        ci_lower=boot_means[low_idx],
        ci_upper=boot_means[high_idx],
        n_pairs=n,
        n_resamples=n_resamples,
    )


def percentile(values: Sequence[float | int], q: float) -> float:
    """Compute linear-interpolated percentile ``q`` in ``[0, 100]``."""
    if not 0.0 <= q <= 100.0:
        raise ValueError(f"Percentile q must be in [0, 100], got {q}")
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (q / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac
