"""
The database connection contract.

Every database in this system is opened through `db.py`. These tests pin the
three properties the rest of the codebase now relies on:

  1. `connect_ro` RAISES on a missing file — it never creates one.
     A plain `sqlite3.connect(path)` silently creates an empty database, so a
     reader pointed at a wrong path quietly succeeds and returns nothing. That
     is how two dashboard readers ended up opening component_scores.db
     read-WRITE, against a documented "never writes" invariant.

  2. The context managers CLOSE. sqlite3's own `with` block commits or rolls
     back a TRANSACTION and leaves the connection open, so

         with sqlite3.connect(path) as conn:      # leaks

     leaks a handle every call. `dashboard.get_latest_scores` did exactly this
     every 30 seconds. test_context_managers_close is the direct counter.

  3. `read_only` cannot write.

Pure: uses tmp_path and :memory:, never touches data/. Safe at any time.

Run:  venv/bin/python -m pytest tests/test_db.py -q
"""

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from store import db  # noqa: E402


@pytest.fixture
def made(tmp_path):
    """An existing database with one row."""
    path = str(tmp_path / "made.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()
    return path


# ------------------------------------------------------- missing files

def test_connect_ro_raises_on_a_missing_file(tmp_path):
    """The whole point: a reader must fail loudly, not invent an empty database."""
    missing = str(tmp_path / "nope.db")
    with pytest.raises(sqlite3.OperationalError):
        db.connect_ro(missing)
    assert not os.path.exists(missing), "read-only open must not create the file"


def test_read_only_context_manager_raises_on_a_missing_file(tmp_path):
    missing = str(tmp_path / "nope.db")
    with pytest.raises(sqlite3.OperationalError):
        with db.read_only(missing):
            pass
    assert not os.path.exists(missing)


def test_connect_rw_creates_a_missing_file(tmp_path):
    path = str(tmp_path / "fresh.db")
    conn = db.connect_rw(path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    assert os.path.exists(path)


# ------------------------------------------------------- read-only really is

def test_read_only_refuses_writes(made):
    with db.read_only(made) as conn:
        assert conn.execute("SELECT x FROM t").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO t VALUES (2)")


# ------------------------------------------------------- closing

def test_context_managers_close(made):
    """
    THE IMPORTANT ONE. sqlite3's own context manager does NOT close — these must.
    If this ever fails, the leak that hit the dashboard is back.
    """
    with db.read_only(made) as ro:
        ro.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        ro.execute("SELECT 1")

    with db.read_write(made) as rw:
        rw.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        rw.execute("SELECT 1")


def test_sqlite_own_with_block_does_not_close(made):
    """
    Documents WHY db.py exists. This is stdlib behaviour, not a bug we can fix —
    it is the trap the helpers above exist to remove.
    """
    with sqlite3.connect(made) as leaked:
        leaked.execute("SELECT 1")
    leaked.execute("SELECT 1")      # still open — no exception
    leaked.close()


def test_context_managers_close_even_when_the_body_raises(made):
    with pytest.raises(ValueError):
        with db.read_only(made) as ro:
            raise ValueError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        ro.execute("SELECT 1")


def test_read_write_rolls_back_on_a_database_error(made):
    with pytest.raises(sqlite3.Error):
        with db.read_write(made) as conn:
            conn.execute("INSERT INTO t VALUES (2)")
            conn.execute("INSERT INTO no_such_table VALUES (3)")   # sqlite3.Error
    with db.read_only(made) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


# ------------------------------------------------------- settings

def test_row_factory_is_honoured(made):
    with db.read_only(made, row_factory=sqlite3.Row) as conn:
        row = conn.execute("SELECT x FROM t").fetchone()
        assert row["x"] == 1          # keyed access proves the factory took


def test_read_write_sets_wal_and_synchronous(tmp_path):
    path = str(tmp_path / "pragma.db")
    conn = db.connect_rw(path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1   # 1 == NORMAL
    conn.close()


def test_extra_pragmas_are_applied(tmp_path):
    """engine.py's foreign_keys / cache_size must survive, not be normalised away."""
    path = str(tmp_path / "extra.db")
    conn = db.connect_rw(path, pragmas={"foreign_keys": "ON", "cache_size": -64000})
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA cache_size").fetchone()[0] == -64000
    conn.close()


def test_timeout_is_passed_through(made):
    """Not directly observable from SQLite — assert the call accepts and applies it."""
    conn = db.connect_ro(made, timeout=5.0)
    assert conn.execute("SELECT 1").fetchone()[0] == 1
    conn.close()
