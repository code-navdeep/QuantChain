"""
The z-score yardstick — how a current reading is measured against its own history.

Used by the daily IV reading (`calc/iv_calculator.py`), which scores the IV spread
at every lookback tier, and by the dashboard, which generates the per-tier column
names it reads from `tier_suffixed`.

> ### ⚠ THE YARDSTICK IS MEDIAN AND MAD
>
> Location is the window's median and scale is 1.4826 × its median absolute
> deviation (`robust_location_scale`). Mean and standard deviation have breakdown
> point 0: one extreme day inflates the denominator and shrinks the z of the very
> event the reading exists to detect — at the 22-day floor, 21 ordinary readings
> plus one at 5 sigma deflate every later z by roughly 30%. Median and MAD have
> breakdown point 50%, and 1.4826 puts MAD on the same scale as a standard
> deviation under normality, so the ±2 / ±3 thresholds carry over unchanged.
>
> **The accepted cost.** MAD is zero when MORE THAN HALF of a window's values are
> identical, and the reading then refuses (None) where mean/std would have
> produced a number. Refusing is the honest answer: a scale of zero is not a
> yardstick.

> **None means "no reading", and is not zero.** It arises from too few usable
> values, a window whose MAD is zero, or no current value.
"""
from typing import Dict, Optional, Sequence

import numpy as np

# Trading days of history per tier, longest first. Every one is evaluated; the
# order is presentation only. The shortest is also the global floor — below it
# no tier can qualify.
LOOKBACK_TIERS = (252, 180, 90, 22)

# Below this scale the window is treated as flat and no z-score is produced for
# that tier. Applied to the 1.4826 × MAD scale every tier now uses, and by
# z_from_stats to any scale a caller supplies. Guards against inf and nan
# reaching the database.
STD_FLOOR = 1e-10


def _is_missing(v) -> bool:
    """None, NaN, or pandas NA — all mean 'this observation has no value'."""
    if v is None:
        return True
    try:
        return bool(np.isnan(v))
    except (TypeError, ValueError):
        return v != v


def usable_values(series: Sequence) -> list:
    """The series with holes removed, order preserved (newest first)."""
    return [float(v) for v in series if not _is_missing(v)]


# Consistency constant making MAD an unbiased estimator of sigma for Gaussian
# data: 1 / Phi^-1(0.75). It is what keeps a robust z on the SAME SCALE as a
# classical one — under normality the two agree, so thresholds calibrated
# against std do not need recalibrating against MAD.
MAD_SCALE = 1.4826


def robust_location_scale(series: Sequence):
    """
    (median, 1.4826 * MAD) over the usable values of `series`.

    The daily IV reading scores its spread against this at every tier window.

    WHY ROBUST. Mean and standard deviation have breakdown point 0 — a single
    bad observation moves both without bound. Median and MAD have 50%. The
    asymmetry is what matters here: an outlier inflates the DENOMINATOR, which
    shrinks the z-score of the very event the signal exists to detect. At a
    22-observation floor, 21 draws from N(0,1) plus one at 5.0 give a sample std
    of about 1.43 rather than 1.00, deflating every later z by roughly 30% — a
    genuine 3-sigma event then reads 2.1 and drops a confidence band.

    KNOWN COST. MAD's asymptotic relative efficiency against std is about 37%,
    so at small n the scale estimate is itself noisier. Rousseeuw-Croux Sn (58%)
    or Qn (82%) are the upgrades if that ever bites.

    Returns (None, None) when there is nothing usable, and (median, None) for a
    FLAT window — the location is still meaningful there, the scale is not.
    """
    usable = usable_values(series)
    if not usable:
        return None, None

    arr = np.asarray(usable, dtype=float)
    location = float(np.median(arr))
    scale = MAD_SCALE * float(np.median(np.abs(arr - location)))

    if scale < STD_FLOOR:
        return location, None
    return location, scale


def z_from_stats(current: Optional[float], location: Optional[float],
                 scale: Optional[float]) -> Optional[float]:
    """
    z for a current value against a location and scale already in hand — from a
    SQL aggregate, or from `robust_location_scale`.

    None whenever the result would not be a real number: any missing input, or a
    scale below STD_FLOOR. Never returns inf or nan — NaN compares False against
    every threshold, so it would read as "not extreme" forever while looking like
    a measurement.
    """
    if _is_missing(current) or _is_missing(location) or _is_missing(scale):
        return None
    if float(scale) < STD_FLOOR:
        return None
    return float((float(current) - float(location)) / float(scale))


def tier_suffixed(base: str) -> Dict[int, str]:
    """
    {tier: column name} for a metric — `call_z` -> `call_z_252`, …

    The tier suffix is generated here because LOOKBACK_TIERS lives here. Column
    names are never hand-written: a typo is a column that reads None for ever,
    which renders exactly like "no history yet".
    """
    return {tier: f"{base}_{tier}" for tier in LOOKBACK_TIERS}
