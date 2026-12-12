"""scry daemon client — connect-or-spawn and call().

A1 FR8/FR9: clients connect to the Unix socket, send one JSON request,
read one JSON response, close.  If no daemon is listening, spawn one
as a detached subprocess and retry until it answers (up to 10 s).

Usage::

    client = connect_or_spawn(project_root)
    result = client.call("surface", {"force": False, "path": None})
"""
from __future__ import annotations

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

    # Spawn daemon as a detached subprocess.
    _spawn_daemon(root)

    # Wait for it to answer.
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.1)
        try:
            client.ping()
            return client
        except (ConnectionRefusedError, FileNotFoundError, OSError):
            pass

    raise RuntimeError(
        f"scry daemon did not start within {timeout_s}s "
        f"(socket: {sock_path})"
    )


def _spawn_daemon(project_root: Path) -> None:
    """Launch `scry serve-daemon` in the background (detached)."""
    env = os.environ.copy()
    env["SCRY_PROJECT_ROOT"] = str(project_root)

    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "env": env,
        "start_new_session": True,  # detach from parent session / SIGHUP
    }
    subprocess.Popen(
        [sys.executable, "-m", "scry", "serve-daemon"],
        **kwargs,
    )
