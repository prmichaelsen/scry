"""Daemon acceptance tests (v0.23.0 → v0.30.0).

Acceptance criteria (original):
  AC1  Three `scry serve` processes on one repo share one daemon.
       Only the daemon holds the write lock (flock); show this with a test.
  AC2  kill -9 on the daemon leaves no stale lock — the next client can
       spawn a fresh daemon.
  AC3  A file edited while the daemon is down is indexed by the catch-up
       scan on the next start.
  AC4  Existing tests still pass (checked by the full suite; not repeated).

Acceptance criteria (v0.30.0 — spawn-race fix):
  AC5  N concurrent connect_or_spawn() calls produce exactly ONE daemon
       process — the spawn-lock (daemon.spawn.lock) serialises callers.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from scry.service.migration import run_migrations


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_project(tmp_path: Path) -> Path:
    """Scaffold a minimal .scry project, pre-migrated."""
    project = tmp_path / "project"
    project.mkdir()
    scry_dir = project / ".scry"
    (scry_dir / "data").mkdir(parents=True)
    (scry_dir / "runtime").mkdir(parents=True)
    # Pre-apply schema so the daemon doesn't have to wait on it.
    import sqlite3
    conn = sqlite3.connect(str(scry_dir / "data" / "project.db"))
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)
    conn.close()
    return project


def _start_daemon(project: Path) -> subprocess.Popen:
    """Launch `scry serve-daemon` in the foreground (subprocess)."""
    env = os.environ.copy()
    env["SCRY_PROJECT_ROOT"] = str(project)
    proc = subprocess.Popen(
        [sys.executable, "-m", "scry", "serve-daemon"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return proc


def _wait_for_sock(sock_path: Path, timeout: float = 8.0) -> bool:
    """Return True when the socket file appears and answers ping."""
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
        s.settimeout(10.0)
        while b"\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n")[0])


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDaemonLifecycle:
    def test_daemon_starts_and_answers_ping(self, tmp_path: Path) -> None:
        """Daemon starts, creates socket, responds to ping."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"
        lock_path = project / ".scry" / "runtime" / "daemon.lock"
        proc = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path), "daemon socket never answered"
            resp = _daemon_call(sock_path, "ping")
            assert resp["ok"] is True
            assert "version" in resp["result"]
            assert "pid" in resp["result"]
            # Lock file must exist and contain the daemon's PID.
            assert lock_path.exists()
            pid_in_file = int(lock_path.read_text().strip())
            assert pid_in_file == resp["result"]["pid"]
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class TestSingleWriter:
    """AC1: Only the daemon holds the write lock; second daemon can't start."""

    def test_second_daemon_fails_to_start(self, tmp_path: Path) -> None:
        """A second daemon on the same project must fail because flock is held."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"
        proc1 = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path), "first daemon never answered"

            # Try to start a second daemon on the same project.
            env = os.environ.copy()
            env["SCRY_PROJECT_ROOT"] = str(project)
            proc2 = subprocess.Popen(
                [sys.executable, "-m", "scry", "serve-daemon"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                # Second daemon should exit quickly (non-zero) because flock fails.
                rc = proc2.wait(timeout=5)
                assert rc != 0, "second daemon should have exited with non-zero status"
                stderr = proc2.stderr.read().decode()
                assert "daemon" in stderr.lower() or "lock" in stderr.lower() or "running" in stderr.lower(), (
                    f"expected lock-conflict message, got: {stderr!r}"
                )
            finally:
                if proc2.poll() is None:
                    proc2.kill()
                    proc2.wait()
        finally:
            proc1.terminate()
            proc1.wait(timeout=5)

    def test_flock_held_by_daemon_blocks_non_daemon(self, tmp_path: Path) -> None:
        """While the daemon is running, fcntl.flock(LOCK_EX|LOCK_NB) must
        raise IOError in another process — proving only the daemon can hold
        the write lock."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"
        lock_path = project / ".scry" / "runtime" / "daemon.lock"
        proc = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path), "daemon never answered"

            # Try to acquire the flock in THIS process (simulating an MCP client).
            fd = os.open(str(lock_path), os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    # If we got here, the daemon is NOT holding the lock — fail.
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    pytest.fail("non-daemon process acquired write lock — daemon not holding it")
                except IOError:
                    pass  # Expected: lock is held by daemon
            finally:
                os.close(fd)
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class TestKillNoStaleLock:
    """AC2: kill -9 leaves no stale lock; next daemon starts cleanly."""

    def test_kill9_then_respawn(self, tmp_path: Path) -> None:
        """After kill -9, the next daemon spawns successfully."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"

        # Start and kill daemon.
        proc = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path), "daemon never answered"
            daemon_pid = int(sock_path.parent.joinpath("daemon.lock").read_text().strip())
        finally:
            # kill -9: no SIGTERM, no cleanup handler runs.
            proc.kill()
            proc.wait(timeout=5)

        # Short wait for OS to clean up the process.
        time.sleep(0.2)

        # Socket file may linger; lock file may linger.
        # DaemonServer._acquire_lock uses flock which the kernel releases
        # on process death, so a new daemon must be able to start.
        proc2 = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path, timeout=10), (
                "daemon did not respawn after kill -9 — stale flock?"
            )
            resp = _daemon_call(sock_path, "ping")
            assert resp["ok"] is True
            new_pid = resp["result"]["pid"]
            assert new_pid != daemon_pid, "PID should have changed after respawn"
        finally:
            proc2.terminate()
            proc2.wait(timeout=5)


class TestCatchUpScan:
    """AC3: A file written while the daemon is down is indexed on next start."""

    def test_catchup_indexes_file_written_while_down(self, tmp_path: Path) -> None:
        """Write a file with a @scry.entry marker while daemon is stopped,
        then restart the daemon and verify the marker is indexed."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"

        # Start daemon to initialize the project, then stop it.
        proc = _start_daemon(project)
        assert _wait_for_sock(sock_path), "initial daemon never answered"
        proc.terminate()
        proc.wait(timeout=5)

        # Write a marker file while daemon is down.
        marker_file = project / "agent" / "docs" / "test-catchup.md"
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        marker_file.write_text(
            "<!-- @scry.entry\n"
            "id: task.catchup-test~deadbeef\n"
            "kind: task\n"
            "summary: catch-up scan test marker\n"
            "status: draft\n"
            "weight: 0.5\n"
            "@scry.entry.end -->\n"
            "# Catch-up test\n",
            encoding="utf-8",
        )

        # Restart daemon — catch-up scan should index the new file.
        proc2 = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path, timeout=15), "daemon did not restart"
            # Allow a moment for catch-up scan to complete.
            time.sleep(1.0)

            # Query the DB directly to verify the marker was indexed.
            import sqlite3
            db_path = project / ".scry" / "data" / "project.db"
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id FROM scry__doc WHERE id = ?",
                ("task.catchup-test~deadbeef",),
            ).fetchone()
            conn.close()
            assert row is not None, (
                "task.catchup-test~deadbeef not indexed after catch-up scan — "
                "daemon did not scan files written while it was down"
            )
        finally:
            proc2.terminate()
            proc2.wait(timeout=5)


class TestDaemonClient:
    """DaemonClient.connect_or_spawn works without a running daemon."""

    def test_connect_or_spawn_starts_daemon(self, tmp_path: Path) -> None:
        """connect_or_spawn() spawns and returns a connected client."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"

        from scry.daemon.client import DaemonClient, connect_or_spawn

        # No daemon running yet.
        assert not sock_path.exists()

        client = connect_or_spawn(project_root=project)
        try:
            assert isinstance(client, DaemonClient)
            info = client.ping()
            assert "version" in info
            assert "pid" in info
        finally:
            # Stop the spawned daemon.
            pid = info.get("pid")
            if pid:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            # Wait for socket to disappear.
            deadline = time.monotonic() + 5
            while sock_path.exists() and time.monotonic() < deadline:
                time.sleep(0.1)


class TestSigtermNoDatabaseCorruption:
    """SIGTERM must leave project.db uncorrupted (regression for 0.23.0 bug).

    Before the fix: stop() triggered a WAL checkpoint while daemon threads
    held open write transactions; sys.exit(0) then killed those threads
    mid-write, leaving the WAL inconsistent and page 1 overwritten with
    table-leaf data.

    After the fix: stop() drains handler threads, checkpoints with RESTART,
    closes the write connection, and uses os._exit(0) to avoid Python's
    interpreter-teardown races.
    """

    def test_sigterm_db_integrity(self, tmp_path: Path) -> None:
        """Send SIGTERM and verify the DB passes integrity_check afterwards."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"
        db_path = project / ".scry" / "data" / "project.db"

        # Write a file with a marker so there is at least one indexed doc.
        docs = project / "docs"
        docs.mkdir()
        (docs / "fixture.md").write_text(
            "<!-- @scry.entry\n"
            "id: lesson.sigterm-test~cafebabe\n"
            "kind: lesson\n"
            "summary: SIGTERM corruption regression fixture\n"
            "status: active\n"
            "weight: 0.5\n"
            "@scry.entry.end -->\n"
            "# fixture\n",
            encoding="utf-8",
        )

        proc = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path, timeout=15), "daemon never answered"
            # Allow catch-up scan to run.
            time.sleep(1.0)

            # Fire a surface() request to prime the write connection.
            _daemon_call(sock_path, "surface", {"force": True})

        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        assert db_path.exists(), "project.db missing after SIGTERM"

        import sqlite3
        conn = sqlite3.connect(str(db_path))
        try:
            result = conn.execute("PRAGMA integrity_check").fetchall()
            messages = [row[0] for row in result]
            assert messages == ["ok"], (
                f"project.db integrity_check failed after SIGTERM: {messages}"
            )
        finally:
            conn.close()


class TestConcurrentHandlers:
    """Concurrent surface() calls via the daemon socket must not raise
    ProgrammingError (check_same_thread) and must all succeed.

    Before the fix: _write_conn was created in the main thread;
    handler threads got ProgrammingError on first execute() call.
    After the fix: check_same_thread=False + _write_lock serialises access.
    """

    def test_concurrent_surface_requests(self, tmp_path: Path) -> None:
        """Four simultaneous surface() requests all return ok=True."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"

        docs = project / "docs"
        docs.mkdir()
        for i in range(4):
            (docs / f"doc{i}.md").write_text(
                f"<!-- @scry.entry\n"
                f"id: lesson.concurrent-test-{i}~ab{i:02x}cd{i:02x}ef\n"
                f"kind: lesson\n"
                f"summary: concurrent handler test {i}\n"
                f"status: active\n"
                f"weight: 0.5\n"
                f"@scry.entry.end -->\n"
                f"# doc{i}\n",
                encoding="utf-8",
            )

        proc = _start_daemon(project)
        try:
            assert _wait_for_sock(sock_path, timeout=15), "daemon never answered"
            time.sleep(0.5)

            results: list[dict] = []
            errors: list[Exception] = []

            def call_surface() -> None:
                try:
                    r = _daemon_call(sock_path, "surface", {"force": True})
                    results.append(r)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=call_surface) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            assert not errors, f"concurrent surface() calls raised: {errors}"
            assert all(r.get("ok") for r in results), (
                f"not all surface() calls returned ok=True: {results}"
            )
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class TestSpawnRace:
    """AC5: N concurrent connect_or_spawn() calls produce exactly one daemon.

    Before the fix: each caller independently checked the socket, saw no
    daemon, and called _spawn_daemon().  N concurrent callers produced N
    concurrent spawn attempts; the daemon lock (flock) prevented N daemons
    from persisting, but the race was noisy and slow.

    After the fix: daemon.spawn.lock serialises callers with double-checked
    locking — only one caller ever calls _spawn_daemon(); the rest re-check
    and return the already-running daemon.
    """

    def test_concurrent_connect_or_spawn_one_daemon(self, tmp_path: Path) -> None:
        """8 concurrent connect_or_spawn() calls → exactly 1 daemon PID."""
        project = _make_project(tmp_path)
        sock_path = project / ".scry" / "runtime" / "daemon.sock"
        lock_path = project / ".scry" / "runtime" / "daemon.lock"

        from scry.daemon.client import connect_or_spawn

        pids: list[int] = []
        errors: list[Exception] = []

        def try_spawn() -> None:
            try:
                client = connect_or_spawn(project_root=project, timeout_s=15.0)
                pids.append(client.ping()["pid"])
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=try_spawn) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)

        assert not errors, f"connect_or_spawn raised: {errors}"

        # All callers must have connected to the same daemon.
        unique_pids = set(pids)
        assert len(unique_pids) == 1, (
            f"Expected 1 unique daemon PID, got {len(unique_pids)}: {unique_pids} — "
            "spawn-race guard not working"
        )
        assert len(pids) == 8, f"Expected 8 successful calls, got {len(pids)}"

        # Clean up.
        daemon_pid = unique_pids.pop()
        try:
            os.kill(daemon_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 5
        while sock_path.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
