"""The statistics an A/B test is read with. Pure Python (math only): the API does not ship scipy.

Until 3 Dec 2026 every test was read on raw rates ("35 of 57 against 13 of 36"), looked at daily, and stopped when the
gap looked big. Looking every day at p < 0.05 calls one test in four a win when nothing differs (simulated, 20 looks),
and a raw rate says nothing about how wide the truth may be (#308: +25 points, 95% interval +5 to +45). So:

- two_proportions: the gap between two arms with a two-sided p-value (pooled z-test, or Fisher's exact test when a
  cell is too small for the normal approximation) and Newcombe's 95% interval for the gap;
- srm: whether the arms got the split they were promised (sample ratio mismatch): a broken split makes every other
  number meaningless, so it is read first;
- sample_size_per_arm: how many units each arm needs, decided BEFORE the test starts, for the smallest gap worth
  finding (fixed horizon: no verdict until it is reached, however the rates look);
- verdict: the one state a report shows.

Arms here are independent groups of visitors or conversations (app.experiments splits them at random). Two models
scored on the same questions are paired data and need McNemar's test instead; nothing in this API compares that way.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, erf, exp, lgamma, log, sqrt
from typing import Optional, Sequence

ALPHA = 0.05
POWER = 0.80
# A split this unlikely is a broken split, not chance (the usual SRM threshold: strict, because it is checked at every
# read and a false alarm stops a sound test).
SRM_ALPHA = 0.001
# Below this many expected events in any cell the normal approximation is not trusted: Fisher's exact test instead.
MIN_EXPECTED = 5.0


# ── distributions ─────────────────────────────────────────────────────────

def norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + erf(z / sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """Inverse of norm_cdf, by bisection (exact to 1e-12; it runs a few times per report, never per request)."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    lo, hi = -40.0, 40.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def _gamma_q(a: float, x: float) -> float:
    """Regularized upper incomplete gamma Q(a, x) (Numerical Recipes: series below a + 1, continued fraction above)."""
    if x <= 0.0:
        return 1.0
    gln = lgamma(a)
    if x < a + 1.0:
        term = total = 1.0 / a
        ap = a
        for _ in range(1000):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return max(0.0, 1.0 - total * exp(-x + a * log(x) - gln))
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = tiny if abs(d) < tiny else d
        c = b + an / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return min(1.0, exp(-x + a * log(x) - gln) * h)


def chi2_sf(x: float, df: int) -> float:
    """P(X >= x) for a chi-square with df degrees of freedom."""
    if df < 1:
        raise ValueError("df must be at least 1")
    return _gamma_q(df / 2.0, x / 2.0)


# ── two arms ──────────────────────────────────────────────────────────────

def wilson(x: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Wilson's score interval for one rate."""
    if n <= 0:
        return (0.0, 1.0)
    p = x / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2.0 * n)) / denom
    half = z * sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def newcombe(x_a: int, n_a: int, x_b: int, n_b: int, confidence: float = 0.95) -> tuple[float, float]:
    """Newcombe's hybrid score interval (method 10) for rate_b - rate_a: sound at small counts and near 0 or 1,
    where the plain Wald interval is too narrow."""
    z = norm_ppf(1.0 - (1.0 - confidence) / 2.0)
    pa, pb = x_a / n_a, x_b / n_b
    la, ua = wilson(x_a, n_a, z)
    lb, ub = wilson(x_b, n_b, z)
    d = pb - pa
    low = d - sqrt((pb - lb) ** 2 + (ua - pa) ** 2)
    high = d + sqrt((ub - pb) ** 2 + (pa - la) ** 2)
    return (max(-1.0, low), min(1.0, high))


def _log_choose(n: int, k: int) -> float:
    return lgamma(n + 1) - lgamma(k + 1) - lgamma(n - k + 1)


def fisher_exact(x_a: int, n_a: int, x_b: int, n_b: int) -> float:
    """Two-sided p-value of Fisher's exact test on [[x_a, n_a-x_a], [x_b, n_b-x_b]]: the summed probability of every
    table with the same margins that is no more likely than the one seen."""
    total_x = x_a + x_b
    n = n_a + n_b
    lo, hi = max(0, total_x - n_b), min(total_x, n_a)
    denom = _log_choose(n, total_x)

    def prob(k: int) -> float:
        return exp(_log_choose(n_a, k) + _log_choose(n_b, total_x - k) - denom)

    seen = prob(x_a)
    return min(1.0, sum(p for p in (prob(k) for k in range(lo, hi + 1)) if p <= seen * (1.0 + 1e-7)))


@dataclass(frozen=True)
class Comparison:
    """Arm B against arm A (A is the control)."""
    n_a: int
    x_a: int
    n_b: int
    x_b: int
    rate_a: float
    rate_b: float
    diff: float          # rate_b - rate_a
    ci_low: float        # interval for diff at 1 - alpha (Newcombe; 95% at the default alpha)
    ci_high: float
    p_value: float       # two-sided
    method: str          # "z" or "fisher"


def two_proportions(x_a: int, n_a: int, x_b: int, n_b: int, alpha: float = ALPHA) -> Optional[Comparison]:
    """None while either arm is empty: there is nothing to compare yet. The interval is at the level `alpha` the
    comparison is judged at (1 - alpha), so a Bonferroni-split row shows bounds that match its own alpha."""
    if n_a <= 0 or n_b <= 0:
        return None
    if not (0 <= x_a <= n_a and 0 <= x_b <= n_b):
        raise ValueError("events must be between 0 and the arm's size")
    pa, pb = x_a / n_a, x_b / n_b
    pooled = (x_a + x_b) / (n_a + n_b)
    expected = min(pooled * n_a, (1 - pooled) * n_a, pooled * n_b, (1 - pooled) * n_b)
    if expected < MIN_EXPECTED:
        p_value, method = fisher_exact(x_a, n_a, x_b, n_b), "fisher"
    else:
        se = sqrt(pooled * (1 - pooled) * (1 / n_a + 1 / n_b))
        z = (pb - pa) / se
        p_value, method = 2.0 * (1.0 - norm_cdf(abs(z))), "z"
    low, high = newcombe(x_a, n_a, x_b, n_b, confidence=1.0 - alpha)
    return Comparison(n_a, x_a, n_b, x_b, pa, pb, pb - pa, low, high, min(1.0, p_value), method)


# ── the split ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SplitCheck:
    counts: tuple[int, ...]
    expected_shares: tuple[float, ...]
    chi2: float
    p_value: float
    broken: bool


def srm(counts: Sequence[int], shares: Sequence[float]) -> Optional[SplitCheck]:
    """Sample ratio mismatch: the arms' unit counts against the shares the split promised (chi-square goodness of fit).
    None with fewer than 2 arms or no units yet."""
    if len(counts) != len(shares) or len(counts) < 2:
        return None
    total = sum(counts)
    weight = sum(shares)
    if total <= 0 or weight <= 0:
        return None
    expected = [total * s / weight for s in shares]
    if any(e <= 0 for e in expected):
        return None
    chi2 = sum((c - e) ** 2 / e for c, e in zip(counts, expected))
    p = chi2_sf(chi2, len(counts) - 1)
    return SplitCheck(tuple(counts), tuple(s / weight for s in shares), chi2, p, p < SRM_ALPHA)


# ── planning ──────────────────────────────────────────────────────────────

def sample_size_per_arm(base_rate: float, min_effect: float, alpha: float = ALPHA, power: float = POWER,
                        ratio: float = 1.0) -> int:
    """Units the control arm needs to find an absolute gap of `min_effect` over `base_rate` with a two-sided test
    (the treatment arm needs `ratio` times as many). Decided before the test starts: it is the test's horizon."""
    p1 = base_rate
    p2 = base_rate + min_effect
    if not (0.0 < p1 < 1.0 and 0.0 < p2 < 1.0) or min_effect == 0:
        raise ValueError("base_rate and base_rate + min_effect must be inside (0, 1), min_effect not 0")
    za = norm_ppf(1.0 - alpha / 2.0)
    zb = norm_ppf(power)
    pbar = (p1 + ratio * p2) / (1.0 + ratio)
    a = za * sqrt(pbar * (1 - pbar) * (1 + 1 / ratio))
    b = zb * sqrt(p1 * (1 - p1) + p2 * (1 - p2) / ratio)
    return int(ceil((a + b) ** 2 / min_effect ** 2))


# ── the verdict ───────────────────────────────────────────────────────────

COLLECTING = "collecting"        # the planned size is not reached: no conclusion, whatever the rates say
SPLIT_BROKEN = "split_broken"    # SRM: the arms did not get their shares; fix the split before reading anything
BETTER = "better"                # the treatment's rate is higher, beyond chance
WORSE = "worse"                  # lower, beyond chance
# Planned size reached and the gap not beyond chance. That alone does not rule out a gap as large as the planned one:
# whether it does is read from the interval (ci_low, ci_high against min_effect), and the page says which.
NO_DIFFERENCE = "no_difference"


@dataclass(frozen=True)
class Verdict:
    state: str
    comparison: Optional[Comparison]
    split: Optional[SplitCheck]
    needed_per_arm: int
    progress: float              # smallest arm / needed, 0..1+


def verdict(x_a: int, n_a: int, x_b: int, n_b: int, needed_per_arm: int,
            shares: Optional[Sequence[float]] = (0.5, 0.5), alpha: float = ALPHA) -> Verdict:
    """The state of a two-arm test at a fixed horizon. The split is checked first; the gap is judged only once both
    arms hold the planned number of units, so a daily look never stops a test early on noise. The counts given must be
    those of the fixed horizon (the first `needed_per_arm` units of each arm, ab_report's p_limit): more units read
    later would be a second look. `shares=None`: the caller checks the split itself, on every unit exposed (the
    counts here are capped, so they no longer follow the shares)."""
    comparison = two_proportions(x_a, n_a, x_b, n_b, alpha=alpha)
    split = srm([n_a, n_b], shares) if shares is not None else None
    progress = min(n_a, n_b) / needed_per_arm if needed_per_arm > 0 else 0.0
    if split is not None and split.broken:
        state = SPLIT_BROKEN
    elif comparison is None or progress < 1.0:
        state = COLLECTING
    elif comparison.p_value < alpha:
        state = BETTER if comparison.diff > 0 else WORSE
    else:
        state = NO_DIFFERENCE
    return Verdict(state, comparison, split, needed_per_arm, progress)
