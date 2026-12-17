# <!-- @scry.entry
# id: code.test-own-db-guard~fe9fdde0
# kind: code
# status: active
# weight: 0.6
# tags: ["topic:scry", "scry", "topic:daemon", "daemon", "topic:sqlite", "sqlite", "dms-lock", "sigbus", "watcher"]
# summary: >
#   Regression tests that the scry indexer and watcher never open the live index DB or its -wal/-shm
#   sidecars, even when .scry is a symlink to the real data dir. Proves with /proc/locks that a
#   connection-holding process keeps its SQLite DMS lock after the watcher handler and reindex_file
#   see a -shm event. Also: own db guard, project.db-shm sniff, DMS lock drop, POSIX fcntl close
#   drops locks, Bus error root cause, symlinked .scry, is_scry_own_db_file, reindex_file project.db-shm.
# rationale: >
#   Guards the 2026-12-17 SIGBUS root cause: the daemon's own open+close of project.db-shm dropped its
#   SQLite lock and let the next opener truncate -shm under it.
# applies: changing the watcher exclusion filter, changing reindex_file or _is_binary, debugging daemon Bus error
# seeded_questions:
#   - "does the daemon open its own project.db-shm"
#   - "why does the scry daemon die with Bus error"
#   - "DMS lock dropped after close of project.db-shm"
# @scry.entry.end -->
"""The indexer must never open the live DB or its sidecars (drops SQLite locks)."""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from scry.config import is_scry_own_db_file, scry_data_dir_real
from scry.service.migration import run_migrations
from scry.service.surface import _is_binary, reindex_file
from scry.service.watcher import ScryWatcher, _Handler

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="needs /proc/locks"
)


def _make_project(tmp_path: Path, symlinked: bool) -> tuple[Path, Path]:
    """Project whose .scry is (optionally) a symlink to a dir with no dot part."""
    project = tmp_path / "proj"
    project.mkdir()
    if symlinked:
        real = project / "agent" / "drivers" / "@local" / "scry"
        real.mkdir(parents=True)
        (project / ".scry").symlink_to(real)
    else:
        (project / ".scry").mkdir()
    data = project / ".scry" / "data"
    data.mkdir()
    return project, data


def _holds_dms_lock(path: Path) -> bool:
    """True if this process has a POSIX lock on the file's inode (/proc/locks)."""
    ino = os.stat(path).st_ino
    me = os.getpid()
    for line in Path("/proc/locks").read_text().splitlines():
        parts = line.split()
        if "POSIX" not in parts:
            continue
        try:
            pid = int(parts[parts.index("ADVISORY") + 2])
        except (ValueError, IndexError):
            continue
        if pid == me and f":{ino}" in line:
            return True
    return False


def test_name_matching_covers_db_and_sidecars() -> None:
    for n in ("project.db", "project.db-wal", "project.db-shm", "project.db.backup-1"):
        assert is_scry_own_db_file(Path("/x/y") / n)
    assert not is_scry_own_db_file(Path("/x/y/design.md"))


def test_real_path_under_symlinked_data_dir_is_own_file(tmp_path: Path) -> None:
    project, data = _make_project(tmp_path, symlinked=True)
    odd = data / "anything.bin"
    odd.write_bytes(b"x")
    real = scry_data_dir_real(project)
    assert "/.scry" not in real  # the resolved path has no dot part
    assert is_scry_own_db_file(odd, real)
    assert not is_scry_own_db_file(project / "agent" / "design.md", real)


@pytest.mark.parametrize("symlinked", [False, True])
def test_handler_excludes_shm_and_wal_events(tmp_path: Path, symlinked: bool) -> None:
    project, data = _make_project(tmp_path, symlinked)
    db = data / "project.db"
    c = sqlite3.connect(str(db))
    run_migrations(conn=c)
    c.close()
    w = ScryWatcher(project_root=project, db_path=db, exclude_dirs=[])
    h = _Handler(w)
    real_data = Path(os.path.realpath(data))
    for name in ("project.db", "project.db-wal", "project.db-shm"):
        assert h._excluded(str(real_data / name)), name
        assert h._excluded(str(data / name)), name
    assert not h._excluded(str(project / "agent" / "design" / "foo.md"))


@linux_only
@pytest.mark.parametrize("symlinked", [False, True])
def test_shm_event_does_not_drop_the_dms_lock(tmp_path: Path, symlinked: bool) -> None:
    project, data = _make_project(tmp_path, symlinked)
    db = data / "project.db"
    daemon_conn = sqlite3.connect(str(db))
    daemon_conn.execute("PRAGMA journal_mode=WAL")
    run_migrations(conn=daemon_conn)
    daemon_conn.execute("CREATE TABLE IF NOT EXISTS t(x)")
    daemon_conn.execute("INSERT INTO t VALUES (1)")
    daemon_conn.commit()
    shm = Path(str(db) + "-shm")
    try:
        assert shm.exists()
        assert _holds_dms_lock(shm), "precondition: a live connection holds the DMS lock"

        w = ScryWatcher(project_root=project, db_path=db, exclude_dirs=[])
        h = _Handler(w)
        real_shm = Path(os.path.realpath(shm))
        # What the daemon does on an IN_CLOSE_WRITE for -shm:
        assert h._excluded(str(real_shm))
        other = sqlite3.connect(str(db))
        reindex_file(other, real_shm, Path(os.path.realpath(project)))
        reindex_file(other, shm, project)
        other.close()
        assert _is_binary(shm)

        assert _holds_dms_lock(shm), "reading -shm dropped the daemon's DMS lock"
    finally:
        daemon_conn.close()


@linux_only
def test_control_plain_open_close_does_drop_the_lock(tmp_path: Path) -> None:
    """Proves the lock probe works: the unguarded open+close is what kills it."""
    project, data = _make_project(tmp_path, symlinked=False)
    db = data / "project.db"
    c = sqlite3.connect(str(db))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(x)")
    c.execute("INSERT INTO t VALUES (1)")
    c.commit()
    shm = Path(str(db) + "-shm")
    try:
        assert _holds_dms_lock(shm)
        with shm.open("rb") as f:
            f.read(512)
        assert not _holds_dms_lock(shm)
    finally:
        c.close()
