"""Regression test: external process opening project.db must NOT delete the daemon's WAL.

Root cause (v0.44.0 bug, 2026-12-15):
  The MCP tool scry_db_health opened project.db with a read-write connection
  (get_db()).  SQLite WAL-mode cleanup is per-process: when the last read-write
  connection in a process closes and that process's reference count drops to
  zero, SQLite deletes project.db-wal and project.db-shm from the filesystem —
  even though the daemon process still has the WAL open.  The daemon's fd kept
  the WAL inode alive in memory, but the directory entry was gone.  Subsequent
  readers (new connections, health probes) opened a fresh empty WAL, so daemon
  writes were invisible.  `ls /proc/<daemon_pid>/fd` showed
  `project.db-wal (deleted)`.

Fix:
  scry_db_health now calls get_db_readonly() (mode=ro URI).  Read-only
  connections never trigger WAL/SHM cleanup on close, so the daemon's WAL
  directory entry is preserved.

Tests in this file:
  AC-WAL-1  After an external read-only open+close the daemon's WAL fd is NOT
            marked (deleted) in /proc.
  AC-WAL-2  After the same read-only connection the WAL file still exists on
            disk and an external reader can see writes the daemon made before
            the probe.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scry.service.migration import run_migrations


# ---------------------------------------------------------------------------
# Shared helpers (duplicated from test_daemon.py to keep tests independent)
# ---------------------------------------------------------------------------

def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    scry_dir = project / ".scry"
    (scry_dir / "data").mkdir(parents=True)
    (scry_dir / "runtime").mkdir(parents=True)
    conn = sqlite3.connect(str(scry_dir / "data" / "project.db"))
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)
    conn.close()
    return project


def _start_daemon(project: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["SCRY_PROJECT_ROOT"] = str(project)
    return subprocess.Popen(
        [sys.executable, "-m", "scry", "serve-daemon"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _wait_for_sock(sock_path: Path, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sock_path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.connect(str(sock_path))
                    s.sendall(b'{"method": "ping", "params": {}}\n')
                    data = b""
                    s.settimeout(2.0)
                    while b"\n" not in data:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    resp = json.loads(data.split(b"\n")[0])
                    if resp.get("ok"):
                        return True
            except Exception:
                pass
        time.sleep(0.05)
    return False


def _daemon_call(sock_path: Path, method: str, params: dict | None = None) -> dict:
    req = json.dumps({"method": method, "params": params or {}}) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(str(sock_path))
        s.sendall(req.encode())
        data = b""
        s.settimeout(30.0)
        while b"\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n")[0])


def _wal_fd_deleted(pid: int, db_path: Path) -> bool:
    """Return True if the daemon holds the WAL via a (deleted) fd."""
    wal_name = db_path.name + "-wal"
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
                if wal_name in target and "(deleted)" in target:
                    return True
            except OSError:
                pass
    except (PermissionError, FileNotFoundError):
        pass
    return False


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def running_daemon(tmp_path):
    """Start a daemon, yield (project, proc, sock_path, db_path), stop on teardown."""
    project = _make_project(tmp_path)
    db_path = project / ".scry" / "data" / "project.db"
    sock_path = project / ".scry" / "runtime" / "daemon.sock"

    # Plant a marked file so surface() has something to index (creates WAL frames).
    marked = project / "canary.md"
    marked.write_text(
        "<!-- @scry.entry\n"
        "id: internal.wal-regression-canary~test0001\n"
        "kind: internal\n"
        "summary: WAL regression canary\n"
        "status: active\n"
        "weight: 0.1\n"
        "@scry.entry.end -->\n"
        "# WAL regression canary\n",
        encoding="utf-8",
    )

    proc = _start_daemon(project)
    assert _wait_for_sock(sock_path, timeout=10.0), "daemon did not start"

    # Give the daemon a moment after the socket appears to open write_conn.
    time.sleep(0.3)

    # Drive a surface to establish WAL frames.
    resp = _daemon_call(sock_path, "surface", {"force": False})
    assert resp.get("ok") is True, f"surface failed: {resp}"

    yield project, proc, sock_path, db_path

    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


# ---------------------------------------------------------------------------
# AC-WAL-1 / AC-WAL-2: read-only probe does NOT unlink the daemon's WAL
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not Path("/proc").exists(), reason="requires /proc (Linux)")
def test_readonly_probe_does_not_delete_daemon_wal(running_daemon, tmp_path):
    """
    AC-WAL-1: daemon WAL fd must NOT be (deleted) after an external read-only
              connection opens and closes.
    AC-WAL-2: WAL file exists on disk and an external reader sees the doc the
              daemon indexed.
    """
    project, proc, sock_path, db_path = running_daemon
    wal_path = Path(str(db_path) + "-wal")
    daemon_pid = proc.pid

    # Pre-condition: WAL exists on disk after surface.
    assert wal_path.exists(), "WAL not created by daemon surface; pre-condition failed"

    # Pre-condition: WAL fd is not already deleted.
    assert not _wal_fd_deleted(daemon_pid, db_path), \
        "daemon WAL already deleted before probe — test setup broken"

    # External process: open read-only, query, close.  Uses a subprocess to
    # exercise the cross-process WAL reference-count path.
    probe_code = (
        "import sqlite3, sys\n"
        f"db = r'{db_path}'\n"
        "conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=10)\n"
        "conn.execute('PRAGMA busy_timeout=10000')\n"
        "n = conn.execute('SELECT count(*) FROM scry__doc').fetchone()[0]\n"
        "conn.close()\n"
        "print(n)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, f"probe subprocess failed: {result.stderr}"
    doc_count = int(result.stdout.strip())

    # AC-WAL-1: daemon WAL fd must NOT be (deleted).
    assert not _wal_fd_deleted(daemon_pid, db_path), (
        "daemon's WAL fd is (deleted) after external read-only probe closed — "
        "WAL was unlinked even though daemon still holds it open"
    )

    # AC-WAL-2: WAL file still exists on disk.
    assert wal_path.exists(), (
        "project.db-wal was removed from the filesystem after the probe closed"
    )

    # AC-WAL-2 (bonus): external reader saw at least the canary doc.
    assert doc_count >= 1, "external read-only probe saw 0 docs — WAL unreadable"
