"""
VERIFICATION GATE 4b — every class that owns databases must actually BUILD.

This is the gate a real defect walked straight through. `ComponentCalculator.__init__`
once read a database path seven lines before assigning it; 132 tests were green,
`import oi` succeeded, `py_compile` succeeded, and `oi_daemon` entered a restart loop
with no scoring for a whole session the moment something tried to construct one.

    IMPORTING A MODULE EXECUTES ITS TOP LEVEL AND NEVER RUNS __init__.

That is the entire point. "It imports" is not evidence about construction, and no other
test in this suite constructs any of these objects.

Every DATABASE here is under tmp_path — no production database is touched and no market
data is read, so the suite's contract holds and this is safe during a live session.

One caveat, stated rather than glossed: importing `engine` runs its module-level
logging.basicConfig, which attaches a FileHandler to the real data/logs/engine.log. So a
run of this file may append a couple of INFO lines there ("Enhanced Dhan provider
initialized …"). Appending is safe alongside the running container — separate fds, O_APPEND
— and a log file is neither a database nor market data. But it is a write into data/, so
do not read the sentence above as "this touches nothing".

LAZY INITIALISERS ARE DRIVEN, NOT JUST CONSTRUCTED. GEXCalculator and IVCalculator have
trivial __init__ bodies that only assign attributes; their DDL and their real attribute
reads live in _ensure_initialized(). Constructing them proves nothing, so each test
calls that too — it is where such a defect would actually be.
"""
import importlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import db


@pytest.fixture
def source_db(tmp_path):
    """
    A real, empty options database.

    Six of these constructors check os.path.exists(source_db) and raise
    FileNotFoundError, so the file must exist. None of them reads a table at
    construction time, so it can be empty.
    """
    path = str(tmp_path / "options_database.db")
    db.connect_rw(path).close()
    return path


# ------------------------------------------------------------------ readers
def test_options_reader_builds(source_db):
    from store.options_reader import OptionsReader
    reader = OptionsReader(source_db=source_db)
    assert reader.source_db == source_db


def test_options_reader_refuses_a_missing_source(tmp_path):
    """The exists-check is the contract, not an accident — it must keep raising."""
    from store.options_reader import OptionsReader
    with pytest.raises(FileNotFoundError):
        OptionsReader(source_db=str(tmp_path / "nope.db"))


# ------------------------------------------------------------- the scorer
def test_component_calculator_builds_against_tmp(tmp_path, source_db):
    """
    THE REGRESSION ITSELF, kept as a guard: construction once raised
    AttributeError because a database was opened seven lines before its path
    attribute was assigned. It only became writable as a test once every path
    was a constructor parameter — hence the three keywords below.
    """
    from calc.oi import ComponentCalculator
    calc = ComponentCalculator(
        source_db=source_db,
        scores_db=str(tmp_path / "component_scores.db"),
        theses_db=str(tmp_path / "theses.db"),
    )
    assert calc.scores_db == str(tmp_path / "component_scores.db")
    assert calc.theses_db == str(tmp_path / "theses.db")


def test_component_calculator_writes_nothing_outside_tmp(tmp_path, source_db):
    """
    Isolation is the whole reason the three parameters exist. Every database the
    constructor touches must land in tmp_path — if theses_db ever stops being
    threaded to thesis_store, this is what catches it, because thesis_store's
    module default would put theses.db under data/ instead.
    """
    from calc.oi import ComponentCalculator
    ComponentCalculator(
        source_db=source_db,
        scores_db=str(tmp_path / "component_scores.db"),
        theses_db=str(tmp_path / "theses.db"),
    )
    written = {p.name for p in tmp_path.iterdir()}
    assert {"component_scores.db", "theses.db"} <= written


# ------------------------------------------- lazily-initialised calculators
def test_gex_calculator_builds_and_initialises(tmp_path, source_db):
    from calc.gex_calculator import GEXCalculator
    calc = GEXCalculator(source_db=source_db,
                         gex_signals_db=str(tmp_path / "gex_signals.db"))
    calc._ensure_initialized()          # where the DDL and the real reads live
    assert calc._initialized
    assert (tmp_path / "gex_signals.db").exists()


def test_iv_calculator_builds_and_initialises(tmp_path, source_db):
    from calc.iv_calculator import IVCalculator
    calc = IVCalculator(source_db=source_db,
                        iv_signals_db=str(tmp_path / "iv_signals.db"),
                        historical_db=str(tmp_path / "historical.db"))
    calc._ensure_initialized()
    assert calc._initialized
    assert (tmp_path / "iv_signals.db").exists()


@pytest.mark.parametrize("factory", [
    # importlib.import_module, NOT __import__: given a dotted name the latter
    # returns the TOP package (`calc`), not the submodule, so `.GEXCalculator`
    # would raise AttributeError and this test would fail for the wrong reason.
    # Still deferred to call time — this file's whole discipline is that import
    # must not run __init__.
    lambda p, s: importlib.import_module('calc.gex_calculator').GEXCalculator(
        source_db=s, gex_signals_db=str(p / "g.db")),
    lambda p, s: importlib.import_module('calc.iv_calculator').IVCalculator(
        source_db=s, iv_signals_db=str(p / "i.db"), historical_db=str(p / "h.db")),
])
def test_lazy_calculators_refuse_a_missing_source(tmp_path, factory):
    """
    The exists-check lives in _ensure_initialized, NOT __init__, for both —
    so construction succeeds with a bad path and the failure surfaces later. That
    is deliberate (oi_daemon builds them before the engine has made the database),
    and pinning it stops someone "helpfully" moving the check into __init__, which
    would break the daemon's startup ordering.
    """
    calc = factory(tmp_path, str(tmp_path / "does_not_exist.db"))
    with pytest.raises(FileNotFoundError):
        calc._ensure_initialized()


# ------------------------------------------------------------- EOD extractor
def test_historical_extractor_builds(tmp_path, source_db):
    from eod.historical_extractor import HistoricalExtractor
    ex = HistoricalExtractor(source_db=source_db,
                             historical_db=str(tmp_path / "historical.db"))
    assert (tmp_path / "historical.db").exists()
    assert ex.source_db == source_db


# ------------------------------------------------------- the collection engine
def test_personal_dhan_client_builds(tmp_path, source_db, monkeypatch):
    """
    Credentials come in as ARGUMENTS — the env fallback raises without them, and a
    test must never depend on a real token being present.

    ZMQ_BIND_ADDRESS is overridden because __init__ BINDS a PUB socket, and its
    default is tcp://0.0.0.0:5555 — a well-known port on every interface. The
    compose file does not publish 5555 to the host, so there is no clash with a
    running engine container, but a test has no business opening that port at all.
    'tcp://127.0.0.1:*' is ZMQ's ephemeral-port wildcard.
    """
    monkeypatch.setenv('ZMQ_BIND_ADDRESS', 'tcp://127.0.0.1:*')
    from services.engine import PersonalDhanClient

    client = PersonalDhanClient(client_id='test-client',
                                access_token='test-token',
                                db_path=str(tmp_path / "options.db"))
    try:
        assert client.db_path == str(tmp_path / "options.db")
        assert client.zmq_publisher is not None
    finally:
        client.zmq_publisher.close(linger=0)
        client.zmq_context.term()


def test_personal_dhan_client_refuses_missing_credentials(tmp_path, monkeypatch):
    """Fail loudly at construction rather than at the first API call."""
    monkeypatch.setenv('ZMQ_BIND_ADDRESS', 'tcp://127.0.0.1:*')
    monkeypatch.delenv('DHAN_CLIENT_ID', raising=False)
    monkeypatch.delenv('DHAN_ACCESS_TOKEN', raising=False)
    from services.engine import PersonalDhanClient
    with pytest.raises(ValueError):
        PersonalDhanClient(db_path=str(tmp_path / "options.db"))


# The engine's reading of AssetInfo fields over the REAL registry is covered by
# tests/test_sweep_schedule.py, which drives sweep_plan. The grouping test that
# stood here went with _build_collection_groups on 2026-11-16.


@pytest.mark.parametrize("filename", ['services/engine.py', 'services/ohlc_engine.py',
                                      'dashboard/callbacks.py'])
def test_no_module_spells_a_heartbeat_path_itself(filename):
    """
    ⚠ Source-level, because the writer/reader agreement is now STRUCTURAL — both
    sides read heartbeat.py — so asserting it directly would be tautological.
    What can still regress is someone re-adding a literal, which is how this
    started: each path was written twice, in different files.

    The failure is silent in the worst way. `_build_health_group` catches
    FileNotFoundError and renders a RED dot — exactly what an ancient mtime
    renders — so a reader pointed at a path nobody writes is indistinguishable
    from a genuinely dead service. (Grey is the OFF-HOURS branch, which is a
    different thing entirely; this docstring said grey until 2026-08-29, which
    argued against the very reason the test exists.)

    Docstrings and comments are stripped first: the notes explaining why these
    must be shared inevitably name the files, and a raw-source search would
    match the prose rather than the code.
    """
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, filename)).read()
    code = re.sub(r'"""[\s\S]*?"""', '', text)
    code = '\n'.join(l for l in code.split('\n') if not l.strip().startswith('#'))

    assert 'heartbeat' in code, "prose-stripping ate the code — the regex is stale"
    assert 'heartbeat.txt' not in code, (
        f"{filename} spells a heartbeat filename itself; import it from "
        f"heartbeat.py so a writer and its reader cannot drift")


# The four services delegate their startup to services/bootstrap.py.
# dashboard/app.py still carries its own block and joins them at the split.
_BOOTSTRAP_USERS = ['services/engine.py', 'services/ohlc_engine.py',
                    'services/oi_daemon.py', 'services/hit_trigger_daemon.py']
_OWNS_A_BOOTSTRAP_BLOCK = ['services/bootstrap.py', 'dashboard/app.py']


@pytest.mark.parametrize("filename", _BOOTSTRAP_USERS)
def test_every_service_delegates_its_startup_to_bootstrap(filename):
    """
    The ordering below cannot be got wrong if there is no call site that can get
    it wrong. A service that hand-rolls load_dotenv + basicConfig can put them
    back in either order; one that calls bootstrap.configure() cannot, because
    both steps live inside that function.

    Asserted on basicConfig rather than load_dotenv: ohlc_engine legitimately
    calls load_dotenv(override=True) inside _load_credentials, which is about
    credential precedence and has nothing to do with logging.
    """
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, filename)).read()
    code = re.sub(r'"""[\s\S]*?"""', '', text)
    code = '\n'.join(l for l in code.split('\n') if not l.strip().startswith('#'))

    assert 'bootstrap.configure(' in code, (
        f"{filename} no longer routes its startup through services/bootstrap.py")
    assert 'basicConfig(' not in code, (
        f"{filename} configures logging itself again — the load_dotenv/LOG_LEVEL "
        f"ordering is back at a call site where it can be reversed silently")


@pytest.mark.parametrize("filename", _OWNS_A_BOOTSTRAP_BLOCK)
def test_every_service_reads_LOG_LEVEL_after_loading_dotenv(filename):
    """
    ⚠ ORDERING, AND IT IS INVISIBLE. Reading an environment variable at module
    scope BEFORE load_dotenv runs returns the default silently — the setting
    looks honoured and does nothing. No error, no log line; the only symptom is
    a configuration knob that quietly has no effect.

    That trap was walked into twice on 2026-08-27 — once with DHAN_BASE_URL in
    ohlc_engine, once with LOG_LEVEL here. Three of the five services hardcoded
    INFO, and two of those had no load_dotenv at module scope at all, so adding
    the read alone would have changed nothing.

    Prose is stripped: every one of these files carries a comment explaining the
    ordering, and those comments name both things being ordered.
    """
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, filename)).read()
    code = re.sub(r'"""[\s\S]*?"""', '', text)
    lines = [l for l in code.split('\n') if not l.strip().startswith('#')]

    loaded = next((i for i, l in enumerate(lines) if 'load_dotenv(' in l), None)
    read = next((i for i, l in enumerate(lines) if "os.getenv('LOG_LEVEL'" in l), None)

    assert read is not None, f"{filename} no longer reads LOG_LEVEL — it is set in .env"
    assert loaded is not None, f"{filename} reads LOG_LEVEL but never loads .env"
    assert loaded < read, (
        f"{filename} reads LOG_LEVEL at line {read} but only loads .env at {loaded}; "
        f"the value from .env is silently ignored and the default used")


# ------------------------------------------------------------------ OIDaemon
# ==========================================================================
# VERIFICATION GATE 4c — the image must contain every package, and every
# service must be launched as a MODULE
# ==========================================================================
def _dockerfile(root):
    with open(os.path.join(root, 'Dockerfile'), encoding='utf-8') as f:
        return f.read()


def test_every_package_is_copied_into_the_image():
    """
    GATE 4c. ⚠ REWRITTEN 2026-08-29, because the old form had gone VACUOUS.

    It compared root `.py` files against per-file `COPY x.py .` lines. That was
    right while modules lived at the root — on 2026-08-06 `oi_marking.py` was
    extracted there and left out of the COPY list, the engine retried
    ModuleNotFoundError for ever, and since the engine is the sole data producer
    nothing reached options_data and component_scores stopped advancing.

    The restructure then moved the last root module into a package. Both sides of that
    comparison are now EMPTY SETS, so it passed against any Dockerfile at all —
    including one with every COPY line deleted. Verified before replacing it.

    The purpose is unchanged and the risk is WORSE, not smaller: one omitted
    `COPY <pkg>/ <pkg>/` takes out every module in that package at once, where a
    missed file took out one. Nothing else in this repo would notice — the suite
    runs on the HOST, where every package is importable by definition.

    A package is a directory with an `__init__.py` and no `requirements.txt` of its
    own. A directory that carries its own requirements file is a separate program
    that happens to sit in this repository — it declares its own dependencies, is
    not part of this application, and is not the image's to copy. `assets/` and
    `healthchecks/` are copied too but are not packages, so the converse check asks
    whether a COPYed directory EXISTS rather than whether it is a package.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    packages = {
        d for d in os.listdir(root)
        if not d.startswith('.')
        and os.path.isdir(os.path.join(root, d))
        and os.path.exists(os.path.join(root, d, '__init__.py'))
        and not os.path.exists(os.path.join(root, d, 'requirements.txt'))
    }
    copied = {
        line.split()[1].rstrip('/')
        for line in _dockerfile(root).splitlines()
        if line.strip().startswith('COPY ') and line.split()[1].endswith('/')
    }

    # ⚠ VACUITY GUARD. This is exactly how the previous version died — silently,
    # by both sides becoming empty. If package discovery ever finds nothing, say
    # so loudly instead of passing.
    assert len(packages) >= 9, (
        f"only {len(packages)} packages discovered ({sorted(packages)}) — the "
        f"discovery is stale and this test is asserting nothing")

    missing = packages - copied
    assert not missing, (
        f"package(s) missing from the Dockerfile COPY list: {sorted(missing)} — "
        f"every module inside them is absent from the image, and any service "
        f"importing one enters a restart loop")

    stale = {c for c in copied if not os.path.isdir(os.path.join(root, c))}
    assert not stale, f"Dockerfile COPYs directories that do not exist: {sorted(stale)}"


def test_no_service_is_launched_by_path():
    """
    ⚠ The other half of the same outage, and it fails ONLY in the container.

    `python services/engine.py` puts the FILE's directory (/app/services) on
    sys.path; `python -m services.engine` puts the WORKING directory (/app) there.
    Only the second can resolve `market.strikes`, `store.db`, `calc.oi`. A path
    launch therefore works on a dev machine run from the repo root — where '' is
    already on sys.path — and dies at container startup.

    Source-level because there is nothing to execute: the failure is in how the
    process is started, which no in-process test can observe.

    The four healthchecks/check_*.py ARE launched by path, deliberately. They run
    in their own short-lived process with no working-directory guarantee and must
    survive the app being broken, so they bootstrap sys.path explicitly — see
    healthchecks/_probe.py.
    """
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, 'docker-compose.yml'), encoding='utf-8') as f:
        compose = f.read()

    commands = [line.split('command:', 1)[1].strip()
                for line in compose.splitlines()
                if line.strip().startswith('command:')]

    assert len(commands) == 5, (
        f"expected 5 service commands, found {len(commands)}: {commands}")

    for cmd in commands:
        assert ' -m ' in f' {cmd} ', (
            f"service launched without -m: {cmd!r} — a path launch puts the "
            f"file's own directory on sys.path and no cross-package import "
            f"resolves inside the container")
        assert not re.search(r'\S+\.py\b', cmd), (
            f"service command names a .py path: {cmd!r}")

    # The image's own default, which fires when someone runs the image directly.
    cmd_lines = [l for l in _dockerfile(root).splitlines()
                 if l.strip().startswith('CMD ')]
    assert len(cmd_lines) == 1, f"expected one CMD, found {cmd_lines}"
    assert '"-m"' in cmd_lines[0], (
        f"the Dockerfile CMD is not a module launch: {cmd_lines[0]!r}")


def test_oi_daemon_builds_in_isolation(tmp_path, source_db):
    """
    The whole daemon — ComponentCalculator, both signal calculators and the ZMQ
    subscriber — built without a single write reaching data/.

    THIS WAS SKIPPED UNTIL 2026-08-06. oi_daemon.py did not pass theses_db, so it
    fell back to its module default and constructing an OIDaemon wrote to the
    production data/theses.db — the exact isolation the path parameters were added
    to provide, defeated at the only site that builds one.

    Two other blockers in the same __init__ are DELIBERATE daemon behaviour, so the
    test works around them rather than asking for them to change:

      * the wait loop sleeps up to 300s for source_db, because the daemon starts
        before the engine has created it. The fixture creates the file first, so the
        loop exits on its first check.
      * it installs SIGINT/SIGTERM handlers on the CALLING process. Left in place
        those would hijack Ctrl-C for the rest of the pytest run, so they are saved
        and restored below.
    """
    import signal as _signal
    from services.oi_daemon import OIDaemon

    saved = {s: _signal.getsignal(s) for s in (_signal.SIGINT, _signal.SIGTERM)}
    daemon = None
    try:
        daemon = OIDaemon(
            source_db=source_db,
            scores_db=str(tmp_path / "component_scores.db"),
            # Port 1, nothing listening. ZMQ connect() is lazy and non-blocking, so
            # this neither fails nor reaches any real publisher.
            zmq_address='tcp://127.0.0.1:1',
        )
        assert daemon.calculator is not None
        assert daemon.gex_calculator is not None
        assert daemon.iv_calculator is not None

        # The regression: this used to be created under data/.
        assert daemon.calculator.theses_db == str(tmp_path / "theses.db")
        assert (tmp_path / "theses.db").exists()
    finally:
        if daemon is not None:
            daemon._cleanup()        # closes the ZMQ socket + context, stops the pool
        for sig, handler in saved.items():
            _signal.signal(sig, handler)
