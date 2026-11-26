"""
services/engine.py::sweep_plan and collect_full_cycle — what each sweep fetches.

The decision they encode (2026-11-16): every INTRADAY sweep fetches the FRONT expiry
of every asset and nothing else, because Dhan's option-chain endpoint passes about
11.4 requests a minute at best (ten per rolling ~65 s window, the pacer absorbing one
refusal per cycle at the 3.5 s floor) and 84 front expiries are that whole budget
(~7.4 min — two snapshots in every 15-minute block). The back expiries feed one
computation, the
constant-maturity IV, which takes one observation per asset per day, so they are
fetched ONCE a day by collect_full_cycle, after the window closes, ahead of the
end-of-day tasks.

Driven over the REAL registry on purpose, taking over the duty of the deleted grouping
test: the engine reads its asset attributes off asset_config.AssetInfo, and main() is
untested, so a renamed or removed field would otherwise surface only at container
startup — where `restart: unless-stopped` turns an AttributeError into a permanent
restart loop with no collection at all. Counts are asserted as RELATIONSHIPS to the
roster, never as literals, so a legitimate CSV edit does not fail them.

Run:  venv/bin/python -m pytest tests/test_sweep_schedule.py -q
"""
import os
import sys
from dataclasses import replace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.asset_config import get_all_assets                       # noqa: E402
from services import engine as E                                     # noqa: E402
from services.engine import (SWEEP_FRONT, SWEEP_FULL,               # noqa: E402
                             collect_full_cycle, sweep_plan)


@pytest.fixture(scope='module')
def assets():
    roster = get_all_assets()
    assert roster, "the registry is empty — the CSV or asset_config is broken"
    return roster


class _RecordingEngine:
    """Stands in for PersonalDhanClient: records every collect_asset call."""

    def __init__(self, fail_for=()):
        self.calls = []
        self.fail_for = set(fail_for)

    def collect_asset(self, asset_id, segment_code, num_expiries, sweep_role):
        self.calls.append((asset_id, segment_code, num_expiries, sweep_role))
        return (asset_id, segment_code) not in self.fail_for


# ============================================================================
# The intraday sweep — front expiry only
# ============================================================================
def test_every_asset_fetches_exactly_one_expiry_with_the_front_role(assets):
    plan = sweep_plan(assets)
    assert len(plan) == len(assets)
    for asset, n, role in plan:
        assert n == 1, f"{asset.asset_name} fetches {n} expiries intraday"
        if asset.number_expiries > 1:
            assert role == SWEEP_FRONT


def test_csv_order_is_preserved_and_every_asset_appears_once(assets):
    plan = sweep_plan(assets)
    assert [a.asset_id for a, _, _ in plan] == [a.asset_id for a in assets]


def test_the_plan_takes_no_clock_and_no_sweep_index(assets):
    """
    The rotation and the 15:00 rule are gone: a sweep looks the same at 09:20 and
    at 15:20 and on every iteration. A plan that depended on either would put a
    back expiry into the intraday budget again.
    """
    import inspect
    params = inspect.signature(sweep_plan).parameters
    assert list(params) == ['assets']
    assert not hasattr(E, 'ROTATION') and not hasattr(E, 'FULL_FOR_ALL_FROM')


# ============================================================================
# The role follows the COUNT
# ============================================================================
def test_a_one_expiry_asset_is_full_on_every_sweep(assets):
    """
    ⚠ THE ONE TO KEEP. One expiry IS that asset's whole cycle. Tied to "intraday
    means front", the IV layer would ignore every one of its arrivals and never
    compute for it.
    """
    lone = replace(assets[0], number_expiries=1)
    roster = [lone] + list(assets[1:4])
    asset, n, role = sweep_plan(roster)[0]
    assert (n, role) == (1, SWEEP_FULL)
    assert all(r == SWEEP_FRONT for _, _, r in sweep_plan(roster)[1:])


# ============================================================================
# The post-close full cycle
# ============================================================================
def test_the_full_cycle_asks_every_asset_for_its_configured_count_with_the_full_role(assets):
    fake = _RecordingEngine()
    succeeded, failed = collect_full_cycle(fake, assets)

    assert [(c[0], c[1]) for c in fake.calls] == [(a.asset_id, a.segment_code) for a in assets]
    assert all(n == a.number_expiries for a, (_, _, n, _) in zip(assets, fake.calls))
    assert all(role == SWEEP_FULL for _, _, _, role in fake.calls)
    assert (succeeded, failed) == (len(assets), 0)


def test_the_full_cycle_counts_failures_and_keeps_going(assets):
    """One refused asset must not end the cycle for the 83 behind it."""
    victim = (assets[1].asset_id, assets[1].segment_code)
    fake = _RecordingEngine(fail_for={victim})
    succeeded, failed = collect_full_cycle(fake, assets)

    assert len(fake.calls) == len(assets)
    assert (succeeded, failed) == (len(assets) - 1, 1)


def test_the_full_cycle_stops_on_shutdown(assets, monkeypatch):
    """It honours the same `running` flag as the sweep loop."""
    fake = _RecordingEngine()
    monkeypatch.setattr(E, 'running', False)
    collect_full_cycle(fake, assets)
    assert fake.calls == []
