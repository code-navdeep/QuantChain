"""
`iv_rules` — ONE definition of the IV/RV spread, in Python alone.

The module exists because the spread was written out FOUR times in
iv_calculator.py: twice in SQL (the `as_of_date` branch and the plain one, both
building the historical distribution) and twice in Python (today's value, and a
helper feeding a log line). The SQL and the Python are the two halves of one
comparison — the yardstick and the thing measured against it — so a change to one
and not the other produces a plausible z-score with nothing raised anywhere.

That is settled by removing one of the languages rather than by keeping them in
step: there is deliberately NO SQL form of the spread, because log(IV/RV) needs
`ln()`, which SQLite provides only when compiled with SQLITE_ENABLE_MATH_FUNCTIONS
— present on the dev host, unknown in the python:3.11-slim image the services run
in. `test_there_is_NO_sql_form_of_the_spread` pins that absence.

`test_the_guard_admits_exactly_what_spread_scores` is the one to keep. The guard
predicate is the ONLY remaining seam between SQL and Python: SQL decides which
rows are fetched, Python decides which can be scored, and if they disagree the
history is drawn from a different population than the current value. It carries a
vacuity guard, because a correspondence check over nothing passes for the wrong
reason — which is the classic way this kind of test goes quiet.

Pure functions plus an in-memory database. No project database is touched.

Run:  venv/bin/python -m pytest tests/test_iv_rules.py -q
"""
import math
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market import iv_rules  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (iv, rv) — deliberately includes every shape the guard has to reject.
CASES = [
    (18.0, 15.0),      # ordinary, positive spread
    (12.0, 20.0),      # ordinary, negative spread
    (15.0, 15.0),      # exactly zero
    (60.5, 47.25),     # high-vol regime
    (5.5, 5.25),       # low-vol regime
    (0.01, 12.0),      # tiny but positive IV -> admissible
    (None, 15.0),      # missing IV        -> refused
    (18.0, None),      # missing RV        -> refused
    (0.0, 15.0),       # zero IV           -> refused (log needs IV > 0)
    (-2.0, 15.0),      # negative IV       -> refused
    (18.0, 0.0),       # zero RV           -> refused
    (18.0, -3.0),      # negative RV       -> refused
    (None, None),      # both missing      -> refused
]


# ============================================================================
# ⚠ The SQL guard admits exactly the rows Python can score
# ============================================================================
def _memory_table():
    conn = sqlite3.connect(':memory:')
    conn.execute("CREATE TABLE iv_signals (call_iv REAL, rv_25 REAL)")
    conn.executemany("INSERT INTO iv_signals VALUES (?, ?)", CASES)
    conn.commit()
    return conn


def test_there_is_NO_sql_form_of_the_spread():
    """
    ⚠ Deliberate absence. log(IV/RV) needs ln(), which SQLite provides only when
    compiled with SQLITE_ENABLE_MATH_FUNCTIONS — present on the dev host, unknown
    in the python:3.11-slim image the services run in. So the spread is computed
    in Python over the two raw columns, leaving ONE implementation.

    Re-adding a SQL form would recreate the two-forms-can-drift problem this
    module exists to remove, and would do it in a way that works on a developer's
    machine and fails in the image.
    """
    assert not hasattr(iv_rules, 'spread_sql')


def test_the_guard_admits_exactly_what_spread_scores():
    """
    ⚠ THE ONE TO KEEP. The guard is the only remaining seam between SQL and
    Python: it decides which rows are fetched, and Python decides which can be
    scored. If they disagree, the history is drawn from a different population
    than the current value.
    """
    conn = _memory_table()
    guard = iv_rules.spread_guard_sql('call_iv', 'rv_25')

    admitted = conn.execute(
        f"SELECT call_iv, rv_25 FROM iv_signals WHERE {guard}").fetchall()

    scored = 0
    for iv, rv in admitted:
        assert iv_rules.spread(iv, rv) is not None, (
            f"SQL admitted ({iv}, {rv}); Python refused it")
        scored += 1

    # Vacuity guard: a correspondence check over nothing passes for the wrong
    # reason. CASES has six admissible rows.
    assert scored >= 6, f"only {scored} rows admitted — the guard is too narrow"
    conn.close()


def test_the_guard_refuses_exactly_what_python_refuses():
    """The converse half — a row SQL drops must be one `spread()` cannot score."""
    conn = _memory_table()
    guard = iv_rules.spread_guard_sql('call_iv', 'rv_25')

    rejected = conn.execute(
        f"SELECT call_iv, rv_25 FROM iv_signals WHERE NOT ({guard})").fetchall()

    assert len(rejected) >= 4, "the rejection cases are not reaching the query"
    for iv, rv in rejected:
        assert iv_rules.spread(iv, rv) is None, (
            f"SQL rejected ({iv}, {rv}) but Python scores it")
    conn.close()


def test_every_case_lands_on_exactly_one_side():
    """No row may be both admitted and rejected, and none may be neither."""
    conn = _memory_table()
    guard = iv_rules.spread_guard_sql('call_iv', 'rv_25')
    n_all = conn.execute("SELECT COUNT(*) FROM iv_signals").fetchone()[0]
    n_in = conn.execute(
        f"SELECT COUNT(*) FROM iv_signals WHERE {guard}").fetchone()[0]
    n_out = conn.execute(
        f"SELECT COUNT(*) FROM iv_signals WHERE NOT ({guard})").fetchone()[0]

    assert n_all == len(CASES)
    assert n_in + n_out == n_all, (
        "rows fell through both branches — SQL three-valued logic is leaking "
        "NULLs past the guard")
    conn.close()


# ============================================================================
# spread()
# ============================================================================
@pytest.mark.parametrize("iv, rv", [
    (18.0, 15.0), (12.0, 20.0), (15.0, 15.0), (60.5, 47.25), (0.01, 12.0),
])
def test_spread_is_the_log_ratio(iv, rv):
    assert iv_rules.spread(iv, rv) == pytest.approx(math.log(iv / rv))


def test_equal_iv_and_rv_is_exactly_zero():
    """The centre of the scale. log(1) = 0, so no premium reads as no premium."""
    assert iv_rules.spread(15.0, 15.0) == 0.0


def test_the_spread_is_SCALE_FREE():
    """
    ⚠ THE POINT OF THE LOG FORM. The same proportional premium must give the
    same number at any volatility level.

    IV - RV would give 0.6 in the calm regime and 3.0 in the stressed one — a 5x
    difference with no change in the premium — which makes the series
    heteroskedastic in the vol level and clusters OVERPRICED in high-vol regimes
    for purely mechanical reasons.
    """
    calm = iv_rules.spread(12.6, 12.0)          # +5%
    stressed = iv_rules.spread(63.0, 60.0)      # +5%
    assert calm == pytest.approx(stressed)


def test_small_spreads_approximate_the_relative_difference():
    """
    log(IV/RV) ~= (IV-RV)/RV for small spreads, which is why the +-2 / +-3 sigma
    thresholds stay interpretable across the change.
    """
    assert iv_rules.spread(15.3, 15.0) == pytest.approx(0.3 / 15.0, rel=0.02)


@pytest.mark.parametrize("iv, rv", [
    (None, 15.0), (18.0, None), (None, None),
    (18.0, 0.0), (18.0, -1.0),
    (0.0, 15.0), (-2.0, 15.0),
    (float('nan'), 15.0), (18.0, float('nan')),
])
def test_spread_refuses(iv, rv):
    assert iv_rules.spread(iv, rv) is None


def test_a_non_positive_input_is_refused_not_logged():
    """
    ⚠ NEW WITH THE LOG FORM. A zero or negative IV was harmless under
    subtraction and is a domain error under log — math.log(0) raises and
    math.log(-x) raises. The guard predicate gained `{iv_col} > 0` at the same
    time so SQL and Python still admit the same population.
    """
    assert iv_rules.spread(0.0, 15.0) is None
    assert iv_rules.spread(-2.0, 15.0) is None
    assert 'call_iv > 0' in iv_rules.spread_guard_sql('call_iv', 'rv_25')


# ============================================================================
# classify()
# ============================================================================
@pytest.mark.parametrize("z, expected", [
    (3.5,  (iv_rules.OVERPRICED,  iv_rules.HIGH)),
    (2.5,  (iv_rules.OVERPRICED,  iv_rules.MODERATE)),
    (-2.5, (iv_rules.UNDERPRICED, iv_rules.MODERATE)),
    (-3.5, (iv_rules.UNDERPRICED, iv_rules.HIGH)),
    (0.0,  (None, None)),
    (1.9,  (None, None)),
])
def test_classify(z, expected):
    assert iv_rules.classify(z) == expected


@pytest.mark.parametrize("z", [2.0, -2.0, 3.0, -3.0])
def test_the_boundaries_are_STRICT(z):
    """
    ⚠ Exactly at a threshold is NOT beyond it — every comparison is strict.

    At 3.0 this shows up as `moderate`, not `high`: the value cleared 2.0 but not
    3.0. At 2.0 it shows up as no alert at all.
    """
    status, confidence = iv_rules.classify(z)
    if abs(z) == 2.0:
        assert (status, confidence) == (None, None)
    else:
        assert confidence == iv_rules.MODERATE


@pytest.mark.parametrize("z", [None, float('nan')])
def test_classify_refuses_missing(z):
    assert iv_rules.classify(z) == (None, None)


# ============================================================================
# ⚠ No copy of the rule survives in the calculator
# ============================================================================
def test_iv_calculator_holds_no_threshold_of_its_own():
    """
    Source-level on purpose: a re-added `OVERPRICED_SIGMA = 2.0` runs perfectly
    and is wrong only once someone changes one of the two.
    """
    text = open(os.path.join(_ROOT, 'calc', 'iv_calculator.py')).read()
    for name in ('OVERPRICED_SIGMA', 'UNDERPRICED_SIGMA',
                 'HIGH_OVERPRICED_SIGMA', 'HIGH_UNDERPRICED_SIGMA'):
        assert name not in text, (
            f"iv_calculator has regrown {name}; the classification thresholds "
            f"live in iv_rules so the calculator and the five display sites "
            f"cannot disagree")

    # Named specifically rather than matching 'SIGMA' as a substring, because
    # _DELTA_SIGMA_K = 100*sqrt(pi/2) — the constant of the vega derivation
    # behind the quote gate — is option maths, not a classification threshold,
    # and a substring match would flag it as a false positive.
    #
    # It moved to iv_rules on 2026-08-27 along with the rest of the quote gate.
    # Asserted there rather than deleted: the false-positive reasoning above is
    # why the four names are listed by hand, and it needs a live example to
    # point at.
    rules = open(os.path.join(_ROOT, 'market', 'iv_rules.py')).read()
    assert '_DELTA_SIGMA_K' in rules
    assert '_DELTA_SIGMA_K' not in text, (
        "iv_calculator has regrown the vega constant; it lives in iv_rules so "
        "the quote gate has one definition")


def test_iv_calculator_routes_through_iv_rules():
    """The converse: the rule above is satisfiable by deleting the query."""
    text = open(os.path.join(_ROOT, 'calc', 'iv_calculator.py')).read()
    assert 'iv_rules.spread(' in text
    assert 'iv_rules.spread_guard_sql' in text
    assert 'iv_rules.classify' in text


def test_iv_calculator_computes_no_spread_of_its_own():
    """
    Source-level. A re-added `current_iv - rv` runs perfectly and disagrees with
    the history silently — which is the whole failure mode.
    """
    text = open(os.path.join(_ROOT, 'calc', 'iv_calculator.py')).read()
    for hand_written in ('current_iv - rv', 'iv - rv_val', 'AS spread'):
        assert hand_written not in text, (
            f"iv_calculator has regrown a spread of its own ({hand_written!r})")


def test_iv_rules_is_in_the_dockerfile():
    """
    A module missing from the image puts every importing service into a restart
    loop — oi_marking.py cost a full session of collection that way.

    iv_rules moved into the `market` package on 2026-08-28, so it is covered by a
    DIRECTORY copy rather than its own line. The per-file COPY it used to have is
    gone, and asserting on it would now pass only if someone re-added a line for a
    file that no longer exists at the root.
    """
    text = open(os.path.join(_ROOT, 'Dockerfile')).read()
    assert 'COPY market/ market/' in text, (
        "the market package is missing from the image; iv_rules is imported by "
        "iv_calculator AND the dashboard, so both would fail to start")
