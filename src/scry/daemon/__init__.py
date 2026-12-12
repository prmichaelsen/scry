"""scry shared-daemon module (A1+A2 — concurrency hardening).

Exactly one daemon per project holds the write lock (fcntl.flock) on
project.db.  N MCP clients open project.db read-only for queries;
write operations (surface, sink) are routed to the daemon via a Unix
domain socket.

Public surface:
  DaemonServer  — the daemon process itself
  DaemonClient  — thin client: connect or spawn, then call()
  connect_or_spawn — convenience wrapper
"""
from __future__ import annotations

from scry.daemon.client import DaemonClient, connect_or_spawn  # noqa: F401
from scry.daemon.server import DaemonServer  # noqa: F401

__all__ = ["DaemonServer", "DaemonClient", "connect_or_spawn"]
