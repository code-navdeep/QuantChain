"""
The log files rotate — 20 MB a file, five old files kept — and there is ONE policy for
all five services (2026-11-17).

Until then every service's file handler was a plain FileHandler and the files grew
without bound: engine.log reached 16 MB and oi_daemon.log 21 MB between 29 July and
17 November 2026. The policy lives in services/bootstrap.py (`file_handler`,
LOG_MAX_BYTES, LOG_BACKUP_COUNT); the dashboard, which keeps its own basicConfig block
for the reasons tests/test_construction.py pins, builds its handler through the same
function, so a change to the policy reaches all five files at once.

No .env is read here (`load_dotenv` is stubbed), the log directory is a tmp_path, and
the root logger's handlers are restored after the one test that reconfigures it.

Run:  venv/bin/python -m pytest tests/test_log_rotation.py -q
"""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import bootstrap  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    """Point the policy's directory at a throwaway folder; file_handler must create it."""
    target = tmp_path / "logs"
    monkeypatch.setattr(bootstrap, 'LOG_DIR', str(target))
    return target


@pytest.fixture
def root_logger_restored():
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    yield root
    for h in root.handlers:
        if h not in saved_handlers:
            h.close()
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


# ============================================================================
# The policy
# ============================================================================
def test_the_policy_is_twenty_megabytes_five_kept():
    assert bootstrap.LOG_MAX_BYTES == 20 * 1024 * 1024
    assert bootstrap.LOG_BACKUP_COUNT == 5


def test_file_handler_rotates_at_the_policy(log_dir):
    """The handler every service logs through, built against a tmp directory."""
    handler = bootstrap.file_handler("engine.log")
    try:
        assert isinstance(handler, RotatingFileHandler)
        assert handler.maxBytes == bootstrap.LOG_MAX_BYTES
        assert handler.backupCount == bootstrap.LOG_BACKUP_COUNT
        assert handler.baseFilename == str(log_dir / "engine.log")
        assert log_dir.is_dir(), "file_handler must create the log directory itself"
    finally:
        handler.close()


def test_configure_installs_the_rotating_handler_on_the_root_logger(
        log_dir, root_logger_restored, monkeypatch):
    """
    ⚠ THE ONE TO KEEP. `configure` is what the four services call; if it ever
    builds the file handler itself again instead of through `file_handler`, the
    policy silently stops applying to them while this file's other tests stay green.
    """
    monkeypatch.setattr(bootstrap, 'load_dotenv', lambda **kwargs: None)   # no .env read
    monkeypatch.delenv('LOG_LEVEL', raising=False)

    bootstrap.configure("oi_daemon.log", override_env=False, force=True)

    root = root_logger_restored
    rotating = [h for h in root.handlers if isinstance(h, RotatingFileHandler)]
    assert len(rotating) == 1, [type(h).__name__ for h in root.handlers]
    assert rotating[0].maxBytes == bootstrap.LOG_MAX_BYTES
    assert rotating[0].backupCount == bootstrap.LOG_BACKUP_COUNT
    assert rotating[0].baseFilename == str(log_dir / "oi_daemon.log")
    assert not any(type(h) is logging.FileHandler for h in root.handlers), \
        "a plain FileHandler is back on the root logger"


# ============================================================================
# Source-level: one policy, nowhere a plain FileHandler
# ============================================================================
@pytest.mark.parametrize("filename", ['services/bootstrap.py', 'dashboard/app.py'])
def test_no_plain_file_handler_is_built_anywhere(filename):
    """A re-added logging.FileHandler( would work perfectly and simply never rotate."""
    with open(os.path.join(REPO_ROOT, filename), encoding='utf-8') as f:
        source = f.read()
    executable = [ln for ln in source.splitlines()
                  if 'logging.FileHandler(' in ln and not ln.strip().startswith('#')]
    assert executable == [], f"{filename} builds a plain FileHandler again: {executable}"


def test_the_dashboard_logs_through_the_shared_handler():
    """The dashboard owns its own basicConfig block; the FILE handler must still be bootstrap's."""
    with open(os.path.join(REPO_ROOT, 'dashboard', 'app.py'), encoding='utf-8') as f:
        source = f.read()
    assert 'bootstrap.file_handler(' in source, \
        "dashboard/app.py no longer builds its file handler through services.bootstrap"
