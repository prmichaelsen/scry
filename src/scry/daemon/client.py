"""scry daemon client — connect-or-spawn and call().

A1 FR8/FR9: clients connect to the Unix socket, send one JSON request,
read one JSON response, close.  If no daemon is listening, spawn one
as a detached subprocess and retry until it answers (up to 10 s).

Spawn-race guard: ``connect_or_spawn`` acquires a file-level exclusive
lock (``daemon.spawn.lock``) before attempting to spawn so that N
concurrent callers produce exactly one daemon — not N parallel spawn
attempts that race to the ``_acquire_lock`` inside the daemon.

Usage::

    client = connect_or_spawn(project_root)
    result = client.call("surface", {"force": False, "path": None})
"""
from __future__ import annotations

import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from scry.config import get_project_root


def get_daemon_sock_path(project_root: Path | None = None) -> Path:
    root = project_root or get_project_root()
    return root / ".scry" / "runtime" / "daemon.sock"


def get_daemon_lock_path(project_root: Path | None = None) -> Path:
    root = project_root or get_project_root()
    return root / ".scry" / "runtime" / "daemon.lock"


def get_daemon_spawn_lock_path(project_root: Path | None = None) -> Path:
    """Path to the per-project spawn-coordination lock.

    Held (exclusive, non-blocking) only during the
    check→spawn→wait sequence.  Released immediately once
    the daemon answers ping.  Purpose: serialise concurrent
    ``connect_or_spawn`` callers so at most one of them ever
    calls ``_spawn_daemon``.
    """
    root = project_root or get_project_root()
    return root / ".scry" / "runtime" / "daemon.spawn.lock"


# ---------------------------------------------------------------------------
# DaemonClient
# ---------------------------------------------------------------------------


class DaemonClient:
    """Thin synchronous client. Each call() opens one socket connection."""

    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """Send a request to the daemon and return the result.

        Raises RuntimeError if the daemon returns an error response or
        ConnectionRefusedError / FileNotFoundError if not reachable.
        """
        request = json.dumps({"method": method, "params": params or {}}) + "\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(self.sock_path))
            sock.sendall(request.encode())
            # Collect full response (may arrive in chunks)
            data = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
                if b"\n" in data:
                    break
        line = data.decode().strip()
        response = json.loads(line)
        if not response.get("ok"):
            raise RuntimeError(f"daemon error: {response.get('error', 'unknown')}")
        return response.get("result")

    def ping(self) -> dict[str, Any]:
        """Return daemon version/pid info or raise if not reachable."""
        return self.call("ping")


# ---------------------------------------------------------------------------
# connect_or_spawn
# ---------------------------------------------------------------------------


def connect_or_spawn(
    project_root: Path | None = None,
    timeout_s: float = 10.0,
) -> DaemonClient:
    """Return a DaemonClient connected to the running daemon for project_root.

    If no daemon is listening on the project socket, spawns one as a
    detached background process and waits up to *timeout_s* seconds for
    it to become reachable.

    Spawn-race guard: acquires ``daemon.spawn.lock`` (exclusive, blocking)
    before attempting to spawn so that N concurrent callers produce exactly
    one daemon process.  After acquiring the lock, re-checks the socket
    before spawning (double-checked locking pattern) so callers that blocked
    on the spawn-lock return immediately once the daemon is up.

    Raises RuntimeError if the daemon cannot be contacted within the timeout.
    """
    root = project_root or get_project_root()
    sock_path = get_daemon_sock_path(root)
    client = DaemonClient(sock_path)

    # Fast path: daemon is already up.
    try:
        client.ping()
        return client
    except (ConnectionRefusedError, FileNotFoundError, OSError):
        pass

    # Acquire the spawn-lock so only one caller runs the spawn path at a time.
    spawn_lock_path = get_daemon_spawn_lock_path(root)
    spawn_lock_path.parent.mkdir(parents=True, exist_ok=True)
    spawn_fd = os.open(str(spawn_lock_path), os.O_CREAT | os.O_WRONLY)
    try:
        # Blocking acquire — wait for any in-progress spawn to finish.
        fcntl.flock(spawn_fd, fcntl.LOCK_EX)

        # Double-check: a previous waiter may have already spawned the daemon.
        try:
            client.ping()
            return client
        except (ConnectionRefusedError, FileNotFoundError, OSError):
            pass

        # Still no daemon — spawn one.
        _spawn_daemon(root)

        # Wait for it to answer, then release the spawn-lock.
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            time.sleep(0.1)
            try:
                client.ping()
                return client
            except (ConnectionRefusedError, FileNotFoundError, OSError):
                pass

    finally:
        try:
            fcntl.flock(spawn_fd, fcntl.LOCK_UN)
            os.close(spawn_fd)
        except Exception:
            pass

    raise RuntimeError(
        f"scry daemon did not start within {timeout_s}s "
        f"(socket: {sock_path})"
    )


def _get_daemon_log_path(project_root: Path) -> Path:
    """Return the daemon stderr log path: .scry/runtime/daemon.log."""
    return project_root / ".scry" / "runtime" / "daemon.log"


def _spawn_daemon(project_root: Path) -> None:
    """Launch `scry serve-daemon` in the background, double-forked on POSIX.

    **Why double-fork?**  ``subprocess.Popen`` makes the daemon a direct child
    of the calling process.  When the daemon exits, the kernel keeps its exit
    status as a zombie until the calling process calls ``waitpid()``.  For
    short-lived callers (``scry daemon start`` CLI) this is fine — the caller
    exits quickly and the zombie is immediately reparented to init for reaping.
    But for long-lived callers (the ``scry serve`` MCP server) the daemon
    becomes a persistent zombie until the MCP server session ends.

    The double-fork pattern:
      1. Fork an intermediate child.
      2. Intermediate child forks the daemon (grandchild) and calls
         ``os._exit(0)`` immediately.
      3. The calling process calls ``os.waitpid(intermediate_pid, 0)`` to
         reap the intermediate child (which has already exited).
      4. The daemon is reparented to PID 1 (init) when the intermediate
         child exits.  Init always reaps its children; no zombie.

    On non-POSIX (Windows): ``os.fork`` is absent; fall back to single-fork
    with ``start_new_session=True``.  Zombie accumulation is not an issue on
    Windows.

    stderr is captured to ``.scry/runtime/daemon.log`` (append mode) so that
    crash tracebacks and SIGUSR1 faulthandler dumps are preserved for
    post-mortem diagnosis.  Previously all daemon stderr was discarded.
    """
    env = os.environ.copy()
    env["SCRY_PROJECT_ROOT"] = str(project_root)
    log_path = _get_daemon_log_path(project_root)
    # Ensure the runtime dir exists before opening the log file.
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Size cap: rotate (truncate) the log when it exceeds 1 MB so it
    # never grows unboundedly.  The previous log content is discarded —
    # the log is diagnostic-only and disk pressure matters more than
    # long-term retention here.
    _LOG_MAX_BYTES = 1 * 1024 * 1024  # 1 MB
    try:
        if log_path.exists() and log_path.stat().st_size > _LOG_MAX_BYTES:
            log_path.write_bytes(b"")  # truncate; next open is append
    except OSError:
        pass

    if not hasattr(os, "fork"):
        # Non-POSIX fallback (Windows).
        with open(log_path, "ab") as log_fh:
            subprocess.Popen(
                [sys.executable, "-m", "scry", "serve-daemon"],
                stdout=subprocess.DEVNULL,
                stderr=log_fh,
                stdin=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        return

    # POSIX: double-fork so daemon is reparented to init.
    intermediate_pid = os.fork()
    if intermediate_pid == 0:
        # --- Intermediate child ---
        # Detach from the parent's session so the daemon gets its own.
        os.setsid()
        # Open log before fork so the fd is valid when Popen inherits it.
        # Using os._exit(0) below means no Python teardown runs in this
        # process — the fd is closed by the kernel when this child exits.
        log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        # Spawn the daemon; start_new_session=True makes it session leader.
        subprocess.Popen(
            [sys.executable, "-m", "scry", "serve-daemon"],
            stdout=subprocess.DEVNULL,
            stderr=log_fd,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        # Exit immediately without running Python teardown.
        os._exit(0)
    else:
        # --- Original process ---
        # Wait for the short-lived intermediate child.  It exits in
        # microseconds after Popen; this call never blocks in practice.
        os.waitpid(intermediate_pid, 0)
