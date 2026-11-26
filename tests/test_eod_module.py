"""
eod/eod.py — the EOD workflow and the single owner of the optional-import contract.

Extracted from `engine.py` on 2026-08-07. Verified before deletion by an AST
differential against the originals: `_live_signal_exists` statement-identical, and
`run_eod_tasks` differing in exactly two intended ways — the repeated
`os.path.dirname(os.path.abspath(__file__))` replaced by one `_DATA_DIR`, and
`renew_token` imported package-style. That script cannot run again; this file
pins what it proved.

BOTH FAILURE MODES HERE ARE SILENT — nothing raises, nothing logs:

  * DERIVE A DATA PATH FROM `__file__` and every EOD database path becomes
    `eod/data/…`. The os.path.exists guards simply skip and the whole 15:30
    sequence does nothing: no archival, no backfill, no pruning, no token
    renewal. Healthy container, empty result.
  * LET A BARE-NAME IMPORT BACK IN and the same file loads twice, as
    `historical_extractor` AND `eod.historical_extractor`, giving two class
    objects and two copies of module state.

⚠ THIS FILE USED TO ASSERT "the module lives at the repository root", which was
never the requirement — it was a PROXY for the one above, correct only while the
`__file__` derivation existed. The module moved into `eod/` on 2026-08-28 and both
constants went with it. The check is now on the absence of `__file__` itself, so
the location genuinely stops mattering rather than being pinned by a test.

No database is touched: importing `eod.eod` only resolves imports and sets flags,
and nothing here calls `run_eod_tasks`, which prunes databases, rewrites `.env`
and calls the Dhan API.
"""
import importlib
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eod import eod

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --------------------------------------------------------- the path contract
def test_eod_derives_no_path_from_its_own_location():
    """
    ⚠ THE ONE THAT MATTERS, and source-level on purpose.

    A re-added `os.path.dirname(os.path.abspath(__file__))` would run perfectly
    and point every database path at eod/data/ — where the guards skip and the
    entire sequence quietly does nothing. There is no runtime symptom to assert
    against, so this asserts the construct's absence.

    Docstrings and comments are stripped first: this module explains at length
    why __file__ must not come back, and that explanation names it.
    """
    with open(os.path.join(REPO_ROOT, 'eod', 'eod.py'), encoding='utf-8') as f:
        text = f.read()
    code = re.sub(r'"""[\s\S]*?"""', '', text)
    code = '\n'.join(l for l in code.split('\n') if not l.strip().startswith('#'))

    assert '_DATA_DIR' in code, "prose-stripping ate the code — the regex is stale"
    assert '__file__' not in code, (
        "eod/eod.py derives a path from __file__ again; every EOD database path "
        "becomes eod/data/… and the os.path.exists guards skip in silence")


def test_data_dir_is_relative_to_the_working_directory():
    """The positive statement: the paths land on ./data, which is the bind mount."""
    assert eod._DATA_DIR == "data"
    assert not hasattr(eod, '_PROJECT_ROOT'), (
        "_PROJECT_ROOT is back — it is what made this module's location its "
        "configuration")
    assert os.path.join(eod._DATA_DIR, "historical.db") == "data/historical.db"


# ---------------------------------------------------------- no double-load
# renew_token is parametrised separately: it went to tools/, not eod/, because an
# operator runs it by hand from the two double-click launchers as well as it being
# step 7 of the sequence.
@pytest.mark.parametrize("dotted", ["eod.historical_extractor",
                                    "eod.backfill_signals",
                                    "eod.cleanup_signal_history",
                                    "tools.renew_token"])
def test_eod_programs_resolve_package_style(dotted):
    mod = importlib.import_module(dotted)
    assert mod is not None
    bare = sys.modules.get(dotted.split('.')[-1])
    if bare is not None:
        assert os.path.samefile(mod.__file__, bare.__file__), (
            f"{dotted} is loaded twice under two module names")


def test_historical_extractor_is_ONE_class_everywhere():
    """
    The class identity is what the double-load actually costs. `backfill_signals`
    imported it by bare name until 2026-08-07, so a package-style import in
    eod/eod.py would have produced a second, unrelated class object.
    """
    from eod.historical_extractor import HistoricalExtractor as canonical
    assert eod.HistoricalExtractor is canonical
    backfill = importlib.import_module("eod.backfill_signals")
    assert backfill.HistoricalExtractor is canonical


# ------------------------------------------------------ graceful degradation
def test_optional_modules_are_present_in_this_checkout():
    assert eod._HISTORICAL_EXTRACTOR_AVAILABLE
    assert eod._BACKFILL_AVAILABLE


def test_ensure_historical_schema_degrades_instead_of_raising(monkeypatch, caplog):
    """
    The whole point of the availability flags: a missing or broken EOD toolchain
    must never stop the engine booting. This is the startup path, so a raise here
    would take collection down with it.
    """
    monkeypatch.setattr(eod, '_HISTORICAL_EXTRACTOR_AVAILABLE', False)
    with caplog.at_level('WARNING'):
        eod.ensure_historical_schema()          # must not raise
    assert any('not available' in r.message for r in caplog.records)


def test_ensure_historical_schema_swallows_a_constructor_failure(monkeypatch, caplog):
    """Guarded and non-fatal — it logs and returns, it does not propagate."""
    class _Boom:
        def __init__(self):
            raise RuntimeError("no options_database.db")

    monkeypatch.setattr(eod, '_HISTORICAL_EXTRACTOR_AVAILABLE', True)
    monkeypatch.setattr(eod, 'HistoricalExtractor', _Boom)
    with caplog.at_level('ERROR'):
        eod.ensure_historical_schema()          # must not raise
    assert any('historical.db creation failed' in r.message for r in caplog.records)


# --------------------------------------------------- the originals are gone
def test_engine_no_longer_defines_the_eod_workflow():
    """
    Add-verify-remove: the differential ran with both present, then the originals
    were deleted. Two definitions of this workflow would be worse than one in the
    wrong place — the module-level copy is the one someone would edit.
    """
    from services import engine
    assert not hasattr(engine, 'run_eod_tasks')
    assert not hasattr(engine, '_live_signal_exists')
    assert not hasattr(engine, '_BACKFILL_AVAILABLE')
    assert not hasattr(engine, '_HISTORICAL_EXTRACTOR_AVAILABLE')
    assert engine.eod is eod          # it calls into this module instead


def test_engine_no_longer_manipulates_sys_path():
    """
    The hack existed only so three bare-name imports of the EOD programs would
    resolve. All three moved here as package-style, and eod/ is a regular package
    needing no path setup. Source-level check, because the effect of a re-added
    insert would be invisible at runtime — it would just work, quietly
    reintroducing the double-load risk.
    """
    with open(os.path.join(REPO_ROOT, 'services', 'engine.py'), encoding='utf-8') as f:
        source = f.read()
    executable = [ln for ln in source.splitlines()
                  if 'sys.path' in ln and not ln.strip().startswith('#')]
    assert executable == [], f"services/engine.py manipulates sys.path again: {executable}"
