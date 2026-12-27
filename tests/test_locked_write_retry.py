"""A write that fails on a locked database is tried again, without a sweep."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from scry.service import watcher as watcher_mod
from scry.service import write_retry
from scry.service.watcher import ScryWatcher

from tests.test_indexing_latency import _db, _doc, _project, _w, _wait

BUSY_MS = 100


def _short_timeout(monkeypatch) -> None:
    real = watcher_mod.get_db

    def get_db(path=None):
        conn = real(path)
        conn.execute(f"PRAGMA busy_timeout = {BUSY_MS}")
        return conn

    monkeypatch.setattr(watcher_mod, "get_db", get_db)
    monkeypatch.setattr(write_retry, "RETRY_DELAYS_S", (0.2, 0.3, 0.4))


def _lock(db_path: Path, project: Path) -> sqlite3.Connection:
    # The writer thread must have opened its connection before the lock.
    _w(project / "docs" / "warm.md", _doc("warm"))
    assert _wait(db_path, "warm", timeout=3.0) == "docs/warm.md"
    holder = sqlite3.connect(str(db_path))
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_file_written_while_database_is_locked_is_indexed(tmp_path, monkeypatch, capsys):
    _short_timeout(monkeypatch)
    project, db_path = _project(tmp_path), _db(tmp_path)
    watcher = ScryWatcher(project, db_path, periodic_rescan_s=0)
    watcher.start()
    try:
        watcher.flush()
        holder = _lock(db_path, project)
        _w(project / "docs" / "a.md", _doc("locked"))
        time.sleep(0.5)  # past the debounce and the busy timeout
        holder.rollback()
        holder.close()
        assert _wait(db_path, "locked", timeout=3.0) == "docs/a.md"
        assert "giving up" not in capsys.readouterr().err
    finally:
        watcher.stop()


def test_retries_end_and_name_the_path(tmp_path, monkeypatch, capsys):
    _short_timeout(monkeypatch)
    project, db_path = _project(tmp_path), _db(tmp_path)
    watcher = ScryWatcher(project, db_path, periodic_rescan_s=0)
    watcher.start()
    try:
        watcher.flush()
        holder = _lock(db_path, project)
        _w(project / "docs" / "a.md", _doc("never"))
        seen = ""
        deadline = time.monotonic() + 5.0
        while "a.md' after 3 retries" not in seen and time.monotonic() < deadline:
            time.sleep(0.1)
            seen += capsys.readouterr().err
        holder.rollback()
        holder.close()
        assert "giving up on modify:" in seen and "a.md' after 3 retries" in seen
    finally:
        watcher.stop()
