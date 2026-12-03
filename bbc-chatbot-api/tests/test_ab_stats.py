"""app.ab.stats against published values, and the reading rules it enforces (3 Dec 2026)."""

import os
import random
import sys
from math import comb, sqrt

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.ab import stats as s  # noqa: E402


# ── against the literature ─────────────────────────────────────────────────

def test_newcombe_interval_matches_the_paper():
    # Newcombe (1998), Statistics in Medicine 17:873, example (a): 56/70 against 48/80, method 10: 0.0524 to 0.3339.
    low, high = s.newcombe(48, 80, 56, 70)
    assert (round(low, 4), round(high, 4)) == (0.0524, 0.3339)


def test_fisher_matches_the_lady_tasting_tea():
    # Fisher (1935): 3 of 4 right against 1 of 4, two-sided p = 0.4857.
    assert round(s.fisher_exact(3, 4, 1, 4), 4) == 0.4857


def test_fisher_is_the_hypergeometric_sum():
    # Brute force on a small table: every table with the same margins no more likely than the one seen.
    x_a, n_a, x_b, n_b = 1, 10, 4, 9
    total, n = x_a + x_b, n_a + n_b
    probs = {k: comb(n_a, k) * comb(n_b, total - k) / comb(n, total) for k in range(0, min(total, n_a) + 1)}
    expected = sum(p for p in probs.values() if p <= probs[x_a] * (1 + 1e-9))
    assert s.fisher_exact(x_a, n_a, x_b, n_b) == pytest.approx(expected, rel=1e-9)


@pytest.mark.parametrize("x,df", [(3.841459, 1), (5.991465, 2), (7.814728, 3), (11.070498, 5)])
def test_chi_square_critical_values(x, df):
    assert s.chi2_sf(x, df) == pytest.approx(0.05, abs=1e-6)


def test_normal_quantile():
    assert s.norm_ppf(0.975) == pytest.approx(1.959964, abs=1e-6)
    assert s.norm_ppf(0.8) == pytest.approx(0.841621, abs=1e-6)


# ── the two cases that started this (3 Dec) ────────────────────────────────

def test_the_video_reports_a_one_sided_p_value():
    # 78% against 82% on 800 answers each: z = 2.00, one-sided 2.3% as the video says, two-sided 4.6%.
    c = s.two_proportions(624, 800, 656, 800)
    assert c.method == "z"
    assert c.p_value == pytest.approx(0.0455, abs=1e-4)
    assert c.ci_low > 0


def test_pr_308_was_significant_but_its_gain_is_wide():
    # 13 of 36 (control) against 35 of 57: p = 0.017, but the gain is +4 to +43 points, not "+25".
    c = s.two_proportions(13, 36, 35, 57)
    assert c.p_value == pytest.approx(0.0174, abs=1e-4)
    assert (round(c.ci_low, 2), round(c.ci_high, 2)) == (0.04, 0.43)


def test_the_bing_test_needs_eighteen_weeks_for_five_points():
    # Base 14.6% (26 Nov - 2 Dec), about 100 eligible visitors a week split 50/50.
    assert s.sample_size_per_arm(0.146, 0.05) == 889
    assert s.sample_size_per_arm(0.146, 0.10) == 247


# ── small counts, edges ────────────────────────────────────────────────────

def test_small_counts_go_to_fisher_large_ones_to_z():
    assert s.two_proportions(1, 10, 4, 9).method == "fisher"
    assert s.two_proportions(30, 100, 45, 100).method == "z"


def test_an_empty_arm_compares_nothing():
    assert s.two_proportions(0, 0, 3, 10) is None


def test_events_beyond_the_arm_are_refused():
    with pytest.raises(ValueError):
        s.two_proportions(11, 10, 3, 10)


def test_rates_at_zero_and_one_keep_a_sound_interval():
    c = s.two_proportions(0, 40, 40, 40)
    assert -1.0 <= c.ci_low <= c.diff <= c.ci_high <= 1.0
    assert c.p_value < 1e-6


def test_an_impossible_plan_is_refused():
    with pytest.raises(ValueError):
        s.sample_size_per_arm(0.97, 0.05)


# ── the split ─────────────────────────────────────────────────────────────

def test_a_fair_split_is_not_an_alarm():
    # after_contact on 3 Dec: 82 against 63 at 50/50.
    check = s.srm([82, 63], [0.5, 0.5])
    assert check.p_value == pytest.approx(0.1146, abs=1e-3)
    assert check.broken is False


def test_a_broken_split_is_an_alarm():
    assert s.srm([600, 400], [0.5, 0.5]).broken is True


def test_three_arms_and_uneven_shares():
    assert s.srm([500, 250, 250], [2, 1, 1]).broken is False
    assert s.srm([500, 500], [0.9, 0.1]).broken is True


def test_no_units_no_check():
    assert s.srm([0, 0], [0.5, 0.5]) is None
    assert s.srm([5], [1.0]) is None


# ── the verdict: a fixed horizon ───────────────────────────────────────────

def test_no_verdict_before_the_planned_size_however_big_the_gap():
    v = s.verdict(5, 50, 25, 50, needed_per_arm=889)
    assert v.comparison.p_value < 0.001
    assert v.state == s.COLLECTING


def test_a_broken_split_is_read_before_anything_else():
    v = s.verdict(100, 1000, 300, 2000, needed_per_arm=500)
    assert v.state == s.SPLIT_BROKEN


@pytest.mark.parametrize("x_b,state", [(300, s.BETTER), (150, s.WORSE), (205, s.NO_DIFFERENCE)])
def test_once_the_size_is_reached(x_b, state):
    v = s.verdict(200, 1000, x_b, 1000, needed_per_arm=900)
    assert v.state == state
    assert v.progress >= 1.0


def test_a_fixed_horizon_keeps_false_wins_near_five_percent():
    """The reason for the horizon: with no real difference, judging once at the planned size calls about 5% of tests
    a win; looking every day and stopping at the first p < 0.05 calls far more."""
    rng = random.Random(7)
    tests, days, per_day, rate = 600, 20, 10, 0.2
    peeking = fixed = 0
    for _ in range(tests):
        a = b = n = 0
        stopped = False
        for _ in range(days):
            for _ in range(per_day):
                n += 1
                a += rng.random() < rate
                b += rng.random() < rate
            p = (a + b) / (2 * n)
            if not stopped and 0 < p < 1 and abs(b / n - a / n) / sqrt(p * (1 - p) * 2 / n) > 1.96:
                stopped = True
        peeking += stopped
        fixed += s.verdict(a, n, b, n, needed_per_arm=n).state in (s.BETTER, s.WORSE)
    assert peeking / tests > 0.15
    assert fixed / tests < 0.09


def test_the_interval_follows_the_alpha_the_comparison_is_judged_at():
    wide = s.two_proportions(36, 247, 50, 247, alpha=0.025)
    usual = s.two_proportions(36, 247, 50, 247)
    assert wide.ci_low < usual.ci_low and wide.ci_high > usual.ci_high
    assert wide.p_value == usual.p_value


def test_a_verdict_on_capped_counts_can_skip_the_split_check():
    v = s.verdict(36, 247, 38, 247, 247, shares=None)
    assert v.split is None and v.state == s.NO_DIFFERENCE
