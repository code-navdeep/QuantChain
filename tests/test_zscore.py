"""
The z-score yardstick — analytics/zscore.py.

The daily IV reading scores its spread against the MEDIAN and 1.4826 × MAD of each
tier's window, through `robust_location_scale`, and turns that into a z through
`z_from_stats`. These tests pin the yardstick's reason (an outlier does not drag
the scale) and its accepted cost (a window more than half identical has no scale),
plus the column-name helper the display generates its reads from.

Pure arithmetic: no database, no app, no market data.
"""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analytics.zscore import (LOOKBACK_TIERS, MAD_SCALE, STD_FLOOR,
                              robust_location_scale, tier_suffixed,
                              usable_values, z_from_stats)

NAN = float('nan')


def varied(n, start=0.0):
    """n distinct values, so no deviation from the median repeats by accident."""
    return [float(start + i) for i in range(n)]


# ============================================================================
# Holes and the column-name helper
# ============================================================================
def test_usable_values_preserves_order():
    assert usable_values([3.0, None, 1.0, NAN, 2.0]) == [3.0, 1.0, 2.0]


def test_tier_suffixed_covers_every_tier():
    got = tier_suffixed('call_z')
    assert got == {252: 'call_z_252', 180: 'call_z_180',
                   90: 'call_z_90', 22: 'call_z_22'}
    assert set(got) == set(LOOKBACK_TIERS)


# ============================================================================
# robust_location_scale — median and 1.4826 * MAD
# ============================================================================
def test_location_is_the_median_and_scale_is_the_scaled_mad():
    # deviations from the median (3) are 2,1,0,1,2 -> MAD = 1
    series = [1.0, 2.0, 3.0, 4.0, 5.0]
    location, scale = robust_location_scale(series)
    assert location == pytest.approx(3.0)
    assert scale == pytest.approx(MAD_SCALE * 1.0)


def test_the_scale_constant_puts_mad_on_the_same_footing_as_std():
    """
    1.4826 = 1 / Phi^-1(0.75). It is what lets thresholds calibrated against a
    standard deviation carry over unchanged — for Gaussian data the two scales
    agree, so a +-2 sigma rule keeps meaning +-2 sigma.
    """
    rng = np.random.default_rng(20260823)
    sample = rng.normal(0.0, 1.0, 20000).tolist()
    _, scale = robust_location_scale(sample)
    assert scale == pytest.approx(1.0, rel=0.03)


def test_ONE_OUTLIER_barely_moves_the_robust_scale():
    """
    ⚠ THE ONE TO KEEP. This is the entire reason for the robust estimator.

    Mean and std have breakdown point 0; median and MAD have 50%. The asymmetry
    is what bites: an outlier inflates the DENOMINATOR, shrinking the z-score of
    the very event the signal exists to detect.

    Twenty-one values at 0.0 and one at 5.0 — the classical scale is dragged far
    off while the robust one is untouched. Revert to mean/std and this fails.
    """
    clean = [0.0] * 21 + [1.0]          # a little spread so neither scale is 0
    dirty = [0.0] * 21 + [5.0]

    _, clean_scale = robust_location_scale(clean)
    _, dirty_scale = robust_location_scale(dirty)
    assert dirty_scale == pytest.approx(clean_scale), (
        "the robust scale moved with the outlier — is this mean/std?")

    classical_clean = float(np.std(clean, ddof=1))
    classical_dirty = float(np.std(dirty, ddof=1))
    assert classical_dirty > 4 * classical_clean, (
        "the fixture is not actually exercising an outlier")


def test_a_flat_window_yields_a_location_but_NO_scale():
    """
    None, not 0.0. A flat window produces no reading; a zero denominator would
    be a division waiting to happen, and `z_from_stats` refuses it either way.
    """
    location, scale = robust_location_scale([7.0] * 30)
    assert location == pytest.approx(7.0)
    assert scale is None


def test_a_window_more_than_half_identical_has_no_scale():
    """
    ⚠ THE ACCEPTED COST. MAD is zero when more than half the window's values are
    identical, so the window has no scale — and no reading — where mean/std, with
    any two values differing, produced a number. Twelve of twenty-two identical
    has none; exactly eleven does, because the median then falls between the
    repeated value and the next distinct one, so no deviation is zero.

    Refusing is the honest answer: a scale of zero is not a yardstick.
    """
    twelve = [0.3] * 12 + varied(10, start=1.0)
    eleven = [0.3] * 11 + varied(11, start=1.0)

    assert robust_location_scale(twelve)[1] is None, "MAD is 0 — there must be no scale"
    assert robust_location_scale(eleven)[1] is not None
    assert float(np.std(twelve, ddof=1)) > STD_FLOOR, (
        "the fixture is not flat — mean/std would have answered here")


def test_nothing_usable_yields_nothing():
    assert robust_location_scale([]) == (None, None)
    assert robust_location_scale([None, float('nan')]) == (None, None)


def test_holes_are_skipped_here_too():
    """A hole is absent, not zero."""
    location, scale = robust_location_scale([1.0, None, 3.0, float('nan'), 5.0])
    assert location == pytest.approx(3.0)


# ============================================================================
# z_from_stats — the entry point for callers holding loc/scale already
# ============================================================================
def test_z_from_stats_is_the_obvious_arithmetic():
    assert z_from_stats(7.0, 3.0, 2.0) == pytest.approx(2.0)
    assert z_from_stats(1.0, 3.0, 2.0) == pytest.approx(-1.0)
    assert z_from_stats(3.0, 3.0, 2.0) == pytest.approx(0.0)


@pytest.mark.parametrize("current, location, scale", [
    (None, 3.0, 2.0), (7.0, None, 2.0), (7.0, 3.0, None),
    (float('nan'), 3.0, 2.0), (7.0, float('nan'), 2.0), (7.0, 3.0, float('nan')),
    (7.0, 3.0, 0.0), (7.0, 3.0, STD_FLOOR / 2),
])
def test_z_from_stats_refuses_rather_than_returning_junk(current, location, scale):
    """
    Never inf, never nan. A NaN compares False against every threshold, so it
    reads as "not extreme" forever while looking like a measurement.
    """
    assert z_from_stats(current, location, scale) is None
