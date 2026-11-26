"""
The collapsed Charts-tab pie helpers — _in_category, _bias_counts, _pie_summary.

STANDALONE, not pytest — but ⚠ THE ORIGINAL REASON IS GONE, twice over.

It said: "importing dashboard.py reads component_scores.db at module scope, and
the pytest suite's contract is that it touches no production database." Moving
the app behind a factory removed that module-scope read — that was the entire
point of the change — and since
2026-08-29 this file imports `dashboard.charts`, whose import opens no database
at all (verified). So nothing now stops this becoming a pytest file; it simply
has not been converted, and that is a separate change from repointing an import.

test_sentiment_vectorization.py is NOT the same case and must stay standalone:
it queries component_scores.db directly, by design.

Read-only.

Pins behaviour directly. It CANNOT be a differential: the three counters and the
two inline predicates it replaced (get_bias_counts_for_index / _for_heavy,
get_weighted_bias_counts_for_index, and the duplicated bodies of
asset_belongs_to_index / _heavy) were deleted at extraction, verified first —
717 assertions, 0 deviations.

    venv/bin/python tests/test_pie_helpers.py
"""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market import bias
# charts.py OWNS _in_category, _bias_counts and _pie_summary.
from dashboard import charts as D

FAILS = []


def check(label, actual, expected):
    if actual != expected:
        FAILS.append(f"{label}\n      expected {expected!r}\n      got      {actual!r}")
        print(f"  FAIL  {label}")
    else:
        print(f"  ok    {label}")


# Four assets, one per pie slice, so every branch of bias.pie_category is exercised.
#   A  bullish            in X
#   B  bearish            in X
#   C  neutral, live      in X and Y   <- multi-category, with a space after the comma
#   D  neutral, no thesis in Y
CATEGORIES = {'A': 'X', 'B': 'X', 'C': 'X, Y', 'D': 'Y'}
WEIGHTS = {'A': {'X': 2.0}, 'B': {'X': 3.0}, 'C': {'X': 0.5, 'Y': 1.5}}

FRAME = pd.DataFrame([
    {'underlying_symbol_raw': 'A', 'expiry_raw': '2026-08-25',
     'combined_conviction': 4.0,  'has_live_thesis': True},
    {'underlying_symbol_raw': 'B', 'expiry_raw': '2026-08-25',
     'combined_conviction': -4.0, 'has_live_thesis': True},
    {'underlying_symbol_raw': 'C', 'expiry_raw': '2026-08-25',
     'combined_conviction': 0.0,  'has_live_thesis': True},
    {'underlying_symbol_raw': 'D', 'expiry_raw': '2026-08-25',
     'combined_conviction': 0.0,  'has_live_thesis': False},
])

BULL, BEAR = bias.PIE_BULLISH, bias.PIE_BEARISH
BAL, NONE = bias.PIE_NEUTRAL_BALANCED, bias.PIE_NEUTRAL_NONE

print("=" * 70)
print("_in_category — the ONE membership rule")
print("=" * 70)
check("single tag matches", D._in_category('A', 'X', CATEGORIES), True)
check("single tag rejects other", D._in_category('A', 'Y', CATEGORIES), False)
check("multi tag matches first", D._in_category('C', 'X', CATEGORIES), True)
# The space after the comma is the point: tags are stripped, so ' Y' matches 'Y'.
check("multi tag matches second, whitespace stripped",
      D._in_category('C', 'Y', CATEGORIES), True)
check("unknown symbol is not a member", D._in_category('ZZZ', 'X', CATEGORIES), False)
check("blank cell is not a member", D._in_category('E', 'X', {'E': ''}), False)
# A blank cell must NOT be treated as a category name, or every blank asset would
# join a pie named ''. This is what the falsy guard is for.
check("blank cell does not match a blank category",
      D._in_category('E', '', {'E': ''}), False)

print()
print("=" * 70)
print("_bias_counts — tally 1, or tally the weight")
print("=" * 70)
check("counts by slice, category X",
      D._bias_counts(FRAME, 'X', CATEGORIES), {BULL: 1, BEAR: 1, BAL: 1})
check("counts by slice, category Y",
      D._bias_counts(FRAME, 'Y', CATEGORIES), {BAL: 1, NONE: 1})
# {} is the LEGITIMATE empty-pie result, and create_index_pie_chart renders its
# "No X data" state from it. It must not be confused with a failure.
check("no members yields empty dict",
      D._bias_counts(FRAME, 'NOPE', CATEGORIES), {})

check("weighted sums weights, category X",
      D._bias_counts(FRAME, 'X', CATEGORIES, WEIGHTS),
      {BULL: 2.0, BEAR: 3.0, BAL: 0.5})
# D is a member of Y but carries no weight entry at all -> get_asset_weight
# returns 0.0, so the slice exists with value 0.0 rather than vanishing.
check("weighted keeps a zero-weight member as 0.0",
      D._bias_counts(FRAME, 'Y', CATEGORIES, WEIGHTS), {BAL: 1.5, NONE: 0.0})

# The weight map no longer stores a nan — asset_config._build_weight_map keeps
# only weights > 0 (since 2026-08-28) — but _bias_counts must still propagate one
# rather than drop it: a nan arriving here would mean something upstream broke,
# and dropping it would hide that.
nan_weights = {'A': {'X': float('nan')}}
nan_result = D._bias_counts(FRAME, 'X', CATEGORIES, nan_weights)
check("nan weight propagates rather than being dropped",
      [k for k, v in nan_result.items() if v != v], [BULL])

# Two rows for one symbol: _bias_counts does NOT dedupe — _pie_summary does, before
# calling it. Pinned so the responsibility cannot quietly move.
dupe = pd.concat([FRAME, FRAME.iloc[[0]]], ignore_index=True)
check("_bias_counts does not dedupe (that is _pie_summary's job)",
      D._bias_counts(dupe, 'X', CATEGORIES), {BULL: 2, BEAR: 1, BAL: 1})

print()
print("=" * 70)
print("_pie_summary — the shared four-pie body")
print("=" * 70)
out = D._pie_summary(FRAME, ('X', 'Y'),
                     lambda df, c: D._bias_counts(df, c, CATEGORIES),
                     lambda c: f"{c} Title")
check("one Graph per category", len(out.children), 2)
check("title_fn drives the chart titles",
      [g.figure.layout.title.text for g in out.children],
      ['<i>X Title</i>', '<i>Y Title</i>'])

# EMPTY STATE on the normal path — never the error panel. The two are reached
# differently by construction and must stay distinguishable on screen.
empty = D._pie_summary(FRAME.iloc[0:0], ('X',), lambda df, c: {}, lambda c: c)
check("empty frame returns the empty state, not an error panel",
      empty.children, "No data available")

# Front-expiry dedupe: a multi-expiry instrument counts ONCE, on its nearest expiry.
multi = pd.DataFrame([
    {'underlying_symbol_raw': 'A', 'expiry_raw': '2026-09-29',
     'combined_conviction': -1.0, 'has_live_thesis': True},
    {'underlying_symbol_raw': 'A', 'expiry_raw': '2026-08-25',
     'combined_conviction': 1.0,  'has_live_thesis': True},
])
seen = {}
D._pie_summary(multi, ('X',),
               lambda df, c: seen.update(D._bias_counts(df, c, CATEGORIES)) or {},
               lambda c: c)
check("front expiry wins the dedupe (bullish row, not the later bearish one)",
      seen, {BULL: 1})

print()
print("=" * 70)
if FAILS:
    print(f"RESULT: FAIL — {len(FAILS)} check(s)")
    for f in FAILS:
        print(f"  X {f}")
    sys.exit(1)
print("RESULT: PASS — membership, tallies and the shared pie body all pinned")
