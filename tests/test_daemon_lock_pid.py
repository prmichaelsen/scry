"""daemon.lock holds this daemon's pid and nothing of the previous one."""
from __future__ import annotations

import os

from scry.daemon.server import DaemonServer


def test_lock_file_is_truncated_before_the_pid_is_written(tmp_path):
    server = DaemonServer.__new__(DaemonServer)
    server._lock_path = tmp_path / "daemon.lock"
    server._lock_path.write_text("999999999999")
    server._lock_fd = None
    server._acquire_lock()
    try:
        assert server._lock_path.read_text() == str(os.getpid())
    finally:
        os.close(server._lock_fd)
