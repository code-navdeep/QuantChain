"""
The IV/RV spread rule -- one definition of "how expensive is implied vol relative
to realized vol", plus the thresholds that turn its z-score into a label.

WHY THIS MODULE EXISTS. The spread was written out FOUR times in
iv_calculator.py, in two languages:

    SQL     SELECT ({iv_col} - {rv_col}) AS spread    -- the HISTORICAL distribution
    SQL     the same expression again, in the other query branch
    Python  spread = current_iv - rv                  -- TODAY's value
    Python  (iv - rv_val - mean) / std                -- a helper feeding one log line

The SQL and the Python are the two halves of one comparison: the yardstick, and
the thing measured against it. Change the formula in one and not the other and
the z-score compares two different quantities -- producing a perfectly plausible
number, with nothing raised anywhere. That is the same failure the block-
statistics redesign fixed elsewhere in this system, where a delta across two
snapshots was measured against a baseline of deltas across two blocks.

THERE IS NOW ONE IMPLEMENTATION, IN PYTHON. This module first exported the spread
as a SQL expression too, so the historical query could compute it in the
database. That stopped being viable at the log form: log(IV/RV) needs ln(), which
SQLite provides only when compiled with SQLITE_ENABLE_MATH_FUNCTIONS -- present
on the dev host, unknown in the python:3.11-slim image the services actually run
in. cleanup_signal_history already made this call, grouping in pandas because
"SQLite has no portable standard deviation ... depends on sqrt() being compiled
in".

So the query selects the two columns and spread() maps over them. ONE
implementation is a better answer to "two forms can drift" than any differential
test could be. What stays in SQL is the guard predicate: it belongs in the WHERE
because it decides which rows are fetched at all, and it must admit exactly the
rows spread() can score.

THE THRESHOLDS LIVE HERE TOO. They are leaving iv_calculator. IV/RV fires no
alerts anywhere -- hit_trigger_daemon.py and alert_store.py contain zero IV
references, no alerts_oi.db row, no Telegram push, no notification path of any
kind -- so OVERPRICED / UNDERPRICED is a *rendering* of a stored z rather than a
stored fact, and it is computed at display time from a per-tier z. Five
dashboard.py sites need it. Inlined five times they would drift, which is exactly
what happened before bias.py existed, when bias categorisation ran as five
implementations over three different threshold schemes.

No project imports, no I/O -- the same discipline as bias.py and levels.py.
"""

import math
from typing import Optional, Tuple

# ------------------------------------------------------------------- tenor

# Trading days. Every IV reading is interpolated to this fixed tenor so the
# series is comparable day to day.
#
# ⚠ IT LIVES HERE, NOT IN iv_calculator, BECAUSE THE DISPLAY NEEDS IT TOO. The
# dashboard has to know which RV columns exist and which tenor the IV carries,
# and it cannot import the calculator to find out: iv_calculator calls
# load_holidays() at import, which would put file I/O back into dashboard import
# — precisely what the app-factory work removed. This module is stdlib-only and
# has no project imports, which is what makes it safe for both sides.
#
# ⚠ IT WAS 22, AND 22 MEANT THREE UNRELATED THINGS — the CM tenor, the RV
# window, and the depth of history a lookback tier requires. Only the first is
# this constant.
#
# ⚠ 25 RATHER THAN 22, BECAUSE 22 COST 12 SESSIONS A YEAR. The bracket needs an
# expiry at or below the tenor, and no number of extra expiries can supply one:
# both legs come from the same ascending list and more expiries are always
# longer-dated, so the front month is the shortest thing collected. Consecutive
# last-Tuesdays are 28 or 35 calendar days apart, never more, so the front month
# reaches at most 25 trading days. Across 2026's four five-week cycles:
#
#     tenor 22            12 sessions lost
#     tenor 25, T1 `<`     1 lost  — the day the front month sits exactly on 25
#     tenor 25, T1 `<=`    0 lost  — see iv_calculator._run_cm_pipeline
#     tenor 26             0 lost, but the constant is arbitrary
#
# The T1 leg is INCLUSIVE (`<=`), which is what closes that last session: 25 then
# reaches tenor 26's coverage without tenor 26's arbitrary constant. Verified
# zero lost across 2026-2029. So 25 is not a compromise — it is the largest
# tenor the expiry calendar can always bracket, and the bound does the rest.
CM_TENOR_DAYS = 25

# Realized-vol windows, longest first. These are lengths of a RETURN SAMPLE —
# "how much did the underlying actually move over N trading days".
#
# ⚠ THE SHORTEST IS THE TENOR AND IS NOT A FREE CHOICE. It is the window the
# SPREAD is built from, so it must match the maturity of the implied vol it is
# divided by: log(IV_25d / rv_25). A 25-day implied against a 252-day realized is
# a different quantity, not a longer view of the same one.
#
# ⚠ rv_252, rv_180 AND rv_90 ARE DISPLAY ONLY — the IV card's realized-vol rows,
# the overlay's IV/RV mode, the Charts IV/RV ratio bar. They are computed and
# stored on every snapshot; they simply never enter the spread.
#
# ⚠ THIS SAYS NOTHING ABOUT THE LOOKBACK TIERS. ALL FOUR OF THOSE ARE COMPUTED.
# The sentence above has been misread three times as "three of the four tiers are
# unused", which would be a catastrophe rather than a design. It is not what it
# scopes to. Two different four-item lists share three numbers by convention:
#
#     RV_WINDOWS              (252, 180, 90, 25)  lengths of a RETURN SAMPLE
#     analytics.zscore
#       .LOOKBACK_TIERS       (252, 180, 90, 22)  depths of HISTORY
#
# One spread is formed per day, from rv_25 alone. That ONE number is then
# z-scored FOUR times, against 252 / 180 / 90 / 22 days of past spreads, and all
# eight columns (call and put) are written. The tiers differ in how much memory
# judges today's reading, never in what today's reading IS.
#
# Neither tuple derives from the other, and that is correct — the tenor moved
# 22 -> 25 and the tier set did not.
RV_WINDOWS = (252, 180, 90, CM_TENOR_DAYS)

SPREAD_RV_WINDOW = CM_TENOR_DAYS
SPREAD_RV_COLUMN = f'rv_{CM_TENOR_DAYS}'


def rv_columns() -> tuple:
    """The realized-vol column names, generated — `rv_252` … `rv_25`."""
    return tuple(f'rv_{w}' for w in RV_WINDOWS)


# ------------------------------------------------------------------ vocabulary

OVERPRICED = 'OVERPRICED'
UNDERPRICED = 'UNDERPRICED'

HIGH = 'high'
MODERATE = 'moderate'

# Symmetric on both sides. Valid because the historical MEAN absorbs the
# structural variance risk premium (Indian equity options trade a few points of
# IV above RV in normal regimes), so z = 0 is the true normal rather than a
# biased centre.
MODERATE_SIGMA = 2.0
HIGH_SIGMA = 3.0


# ---------------------------------------------------------------------- spread

def spread(iv: Optional[float], rv: Optional[float]) -> Optional[float]:
    """
    log(IV / RV) — the PROPORTIONAL spread. The one definition, used for both
    the historical distribution and the current value.

    WHY NOT IV - RV. The variance risk premium is proportional, not additive.
    The same 5% premium reads 0.6 in a calm regime (12.6 vs 12.0) and 3.0 in a
    stressed one (63.0 vs 60.0) — a 5x difference in the measured spread with no
    change in the premium. That makes the difference series heteroskedastic in
    the volatility level itself, so z-scoring it against a lookback spanning both
    regimes makes high-vol periods generate large |z| BECAUSE vol is high.
    OVERPRICED would cluster in exactly the regimes where it means least.

    log(IV/RV) is scale-free, so a given z means the same thing at every vol
    level. For small spreads log(IV/RV) ~= (IV-RV)/RV, so the +-2 / +-3 sigma
    thresholds stay interpretable.

    None on any missing input, or a non-positive IV or RV — log needs both
    strictly positive. Those are exactly the rows `spread_guard_sql` excludes,
    so the history and the current value are drawn from one population.
    """
    if iv is None or rv is None:
        return None
    if iv != iv or rv != rv:            # NaN != NaN
        return None
    if iv <= 0 or rv <= 0:
        return None
    return math.log(iv / rv)


def spread_guard_sql(iv_col: str, rv_col: str) -> str:
    """
    The WHERE predicate admitting exactly the rows `spread()` can score.

    ⚠ THERE IS NO SQL FORM OF THE SPREAD ITSELF, deliberately. An earlier draft
    exported one so the historical query could compute the spread in the
    database. The log form would need `ln()`, which SQLite provides only when
    compiled with SQLITE_ENABLE_MATH_FUNCTIONS — present on the dev host, unknown
    in the python:3.11-slim image the services actually run in.
    `cleanup_signal_history` already made this call, grouping in pandas because
    "SQLite has no portable standard deviation ... depends on sqrt() being
    compiled in".

    So the query selects the two columns and `spread()` maps over them in Python.
    That leaves ONE implementation, which is a better answer to "two forms can
    drift" than any differential test.

    The guard stays in SQL because it belongs in the WHERE — it decides which
    rows are fetched at all, and it must admit exactly what `spread()` scores.
    """
    return (f"{iv_col} IS NOT NULL AND {iv_col} > 0 "
            f"AND {rv_col} IS NOT NULL AND {rv_col} > 0")


# ----------------------------------------------------------------- quote quality
#
# Measured in VOLATILITY POINTS, never as a fraction of price.
#
# ⚠ IT LIVES HERE, NOT IN iv_calculator. iv_calculator calls load_holidays() at
# import, so importing the rule from there drags file I/O into every consumer —
# the same reason CM_TENOR_DAYS lives here rather than there.
#
# A contract is admitted only when its bid-ask implies less than this much
# uncertainty in the resulting IV.
#
# ⚠ WHY NOT A RELATIVE SPREAD (ask-bid)/mid. ATM premiums across this roster
# differ by orders of magnitude, so relative spreads do too — roughly 0.1-0.2%
# on BankNifty against 6-13% on a 100-rupee stock. Any threshold tight enough to
# bind on an index rejects most stocks; any threshold loose enough for stocks
# never binds on an index. A price fraction is simply not the invariant.
#
# What matters is not how wide the quote is relative to the premium, but how far
# the quote's ambiguity moves the number being measured. Dividing by vega
# converts a rupee spread into exactly that, and vega already carries both the
# price and the tenor, so the result is comparable across every instrument.
#
# ⚠ WHY 2.0 (1.0 until 2026-11-16). The number comes from an error budget, not an
# observed distribution: the spread this feeds has a standard deviation of roughly
# 3-6 vol points, so 1.0 is about a quarter of one and contributes ~6% of its
# variance; 2.0 is half of one and ~25%. 1.0 was the right line while the layer
# had several attempts a day from live order books. Since 2026-11-16 it has ONE
# attempt a day, from the post-close full cycle, when thinner names' quotes are at
# their widest and the front month's vega is smallest — and on that first day the
# 1.0 line left 6 of 84 assets with no usable pair of expiries, with 3 more resting
# entirely on unquoted contracts admitted by the fallback that used to live below
# (gone). Measured on that day's archived snapshot with the fallback removed: 75 of
# 84 assets form a pair at 1.0, 81 at 2.0, 82 at 2.5, 83 at 3.0. The two that 3.0
# adds carry quote uncertainty equal to the signal's own spread, so their readings
# would be close to noise. 2.0 is the budget's outer line, accepted deliberately: a
# slightly uncertain reading beats no reading; a reading that is mostly quote noise
# does not. Decided by the user, 2026-11-16.
MAX_QUOTE_VOL_POINTS = 2.0

# ⚠ THERE IS NO LAST-PRICE FALLBACK — removed 2026-11-16. A contract without a
# two-sided quote contributes no IV. Until then a one-sided or absent quote fell
# back to `last_price >= 1.00` (a floor justified by tick size). After the close
# that last trade is hours old, priced against a spot that has moved: on
# 2026-11-16's post-close snapshot the fallback admitted 142 bracket contracts
# whose IV differed from their quoted neighbours' by a median of 16.3 vol points
# (43 of the 63 comparable ones by more than 5), and three assets' readings rested
# entirely on such an expiry — "usable" precisely because nobody was quoting it.
# Those were the readings that were actually wrong.

# 100 * sqrt(pi/2). Falls out of phi(0) = 1/sqrt(2*pi) — the same constant that
# converts a straddle price into a vol, which is not a coincidence.
_DELTA_SIGMA_K = 100.0 * math.sqrt(math.pi / 2.0)


def quote_uncertainty_vol_points(bid: float, ask: float, spot: float,
                                 t_years: float) -> Optional[float]:
    """
    The IV uncertainty a bid-ask spread implies, in VOLATILITY POINTS.

        vega  = S * phi(d1) * sqrt(T)          per unit sigma
        dsigma = 100 * sqrt(pi/2) * (ask - bid) / (S * sqrt(T))

    ⚠ VEGA IS DERIVED, NOT READ FROM THE BROKER. options_data carries a `vega`
    column and it is deliberately unused. The market convention is per 1 vol
    point while the textbook definition is per unit sigma — 100x apart — and a
    wrong guess does not fail, it silently admits or rejects EVERYTHING. Deriving
    it makes the units ours.

    ⚠ d1 COLLAPSES AT THE BRACKET STRIKES, which is what removes sigma and the
    rate from the problem. K is the strike immediately above or below spot, so
    ln(S/K) is bounded by the strike spacing as a fraction of spot (~0.005-0.025
    on NSE names), and (r + sigma^2/2)*T is about 0.011 against a denominator
    sigma*sqrt(T) of ~0.0945. That leaves |d1| under about 0.38, and phi(d1)
    within 7% of phi(0) = 0.39894 — typically 2-3%.

    That is far finer than a 2.0-vol-point threshold needs. The residual bias is
    slightly PERMISSIVE: for the lower bracket d1 > 0, so true vega sits below
    the estimate, dsigma is understated, and a contract whose true value is 2.14
    reads 2.00 and is admitted.

    ⚠ WIDER THAN THE BRACKET, THE APPROXIMATION FAILS. Five strikes from spot
    rather than one, |d1| grows with the offset and phi(d1) falls well below
    phi(0) — measured across the roster, the flat-phi(0) vega is off by 14.9% at
    the median and 63.2% at worst out there. The error is PERMISSIVE — true vega
    below the estimate means dsigma understated means admitted — so far rungs
    would be admitted too easily. That is why this gate is for the bracket
    strikes only; the alternative, a per-strike d1, needs sigma and reintroduces
    the circularity this form exists to avoid.

    ⚠ THE CIRCULARITY THIS AVOIDS. Broker vega is a model output that would be
    gating that same model's IV. The flat-phi(0) form needs only spot and time.

    Returns None when it cannot be formed — the caller treats that as unusable.
    """
    if None in (bid, ask, spot, t_years):
        return None
    if spot <= 0 or t_years <= 0 or ask < bid:
        return None
    return _DELTA_SIGMA_K * (ask - bid) / (spot * math.sqrt(t_years))


def quote_is_usable(bid, ask, spot: float, t_years: float) -> bool:
    """
    Is this contract's quote meaningful enough to take an IV from?

    THE ONE RULE for the IV reading's admission. ONE path since 2026-11-16:

      * BOTH QUOTES PRESENT -> the vol-point gate. A wide market means the mid is
        not a trustworthy fair value, and how wide is "wide" is only answerable
        in the units of the thing being measured.

      * BID OR ASK MISSING -> REFUSED. Until 2026-11-16 this fell back to
        `last_price >= 1.00`; see the MAX_QUOTE_VOL_POINTS block above for the
        measurement that removed it. A contract nobody is quoting carries no
        information about today's volatility, however rich its last trade.

    ⚠ NO PRICE FLOOR ON THIS PATH. A tight two-sided market on a 0.60 premium is
    perfectly measurable and is admitted.

    ⚠ NO IV FILTER, DELIBERATELY. Quote quality is judged from the QUOTE, never
    from the value being measured. An IV floor truncates the LEFT TAIL of the
    distribution being z-scored, and an anomalously low IV is exactly what the
    signal exists to find — so it skews the distribution rather than narrowing
    it, biasing location up and scale down.

    A missing quote arrives as 0 rather than None: engine.py stores
    `top_bid_price or 0`. Both are refused by the `> 0` test — and so is a
    column the caller's QUERY did not select, which `row.get` hands over as None.
    A dropped SELECT column therefore refuses EVERY contract (no IV row for any
    asset) rather than admitting them all on a floor, as it did until 2026-11-16.

    ⚠ THE RETURN IS WRAPPED IN bool() ON PURPOSE. Both callers pass values off
    a pandas row, so the comparison evaluates to numpy.bool_ — which, unlike
    numpy.float64, is NOT a subclass of the Python type. Truthiness works either
    way, so `if usable:` hides it, but `is True` / `is False` silently answers
    False for a numpy True. Returning the annotated type is the fix.
    """
    if bid is None or ask is None or not (bid > 0 and ask > 0):
        return False
    dsigma = quote_uncertainty_vol_points(bid, ask, spot, t_years)
    return bool(dsigma is not None and dsigma <= MAX_QUOTE_VOL_POINTS)


# ------------------------------------------------------------------ classify

def classify(z: Optional[float]) -> Tuple[Optional[str], Optional[str]]:
    """
    A spread z-score as (status, confidence).

    Returns (None, None) inside the band, and for None or NaN. NaN is guarded
    explicitly even though it would fall through anyway -- every comparison
    against NaN is False -- because relying on that reads as an oversight.
    """
    if z is None or z != z:      # NaN != NaN
        return None, None
    if z > HIGH_SIGMA:
        return OVERPRICED, HIGH
    if z > MODERATE_SIGMA:
        return OVERPRICED, MODERATE
    if z < -HIGH_SIGMA:
        return UNDERPRICED, HIGH
    if z < -MODERATE_SIGMA:
        return UNDERPRICED, MODERATE
    return None, None
