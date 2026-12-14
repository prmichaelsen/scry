"""Watcher staleness helpers — shared by scry_db_health, scry_sql, scry_grep.

Reads the daemon watcher-heartbeat file (.scry/runtime/watcher_heartbeat)
and computes the age of the last heartbeat.  Used to detect a hung daemon
that stays alive (keeping the socket + write lock) but stops indexing.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from scry.config import get_heartbeat_path, get_project_root

# Seconds after which a watcher is considered stale.
# The daemon writes every WATCHER_HEARTBEAT_INTERVAL_SECS (30 s).
# 120 s = 4× the interval — tolerates up to 3 missed heartbeats.
STALE_THRESHOLD_SECS: int = 120

# Human-readable warning prefix added to query tool responses.
_WARNING_PREFIX = "[scry-index-warning]"


def read_watcher_heartbeat(
    project_root: Optional[Path] = None,
) -> Tuple[Optional[datetime], Optional[float]]:
    """Read the watcher heartbeat file.

    Returns (alive_at, age_secs):
      alive_at:  the last heartbeat timestamp as a UTC-aware datetime,
                 or None if the heartbeat file is absent or unreadable.
      age_secs:  seconds since alive_at (float), or None if alive_at is None.
    """
    path = get_heartbeat_path(project_root)
    if not path.exists():
        return None, None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        # Accept both "Z" suffix and "+00:00" offset.
        raw = raw.replace("Z", "+00:00")
        alive_at = datetime.fromisoformat(raw)
        if alive_at.tzinfo is None:
            alive_at = alive_at.replace(tzinfo=timezone.utc)
        now = datetime.now(tz=timezone.utc)
        age_secs = (now - alive_at).total_seconds()
        return alive_at, age_secs
    except Exception:
        return None, None


def watcher_status_fields(
    project_root: Optional[Path] = None,
) -> dict:
    """Return a dict of watcher-status fields for `scry_db_health` output.

    Keys:
      watcher_alive_at   ISO-8601 UTC string of the last heartbeat, or null
      watcher_age_secs   seconds since the heartbeat (float), or null
      watcher_status     "ok" | "stale" | "absent"
    """
    alive_at, age_secs = read_watcher_heartbeat(project_root)
    if alive_at is None:
        return {
            "watcher_alive_at": None,
            "watcher_age_secs": None,
            "watcher_status": "absent",
        }
    status = "stale" if age_secs is not None and age_secs >= STALE_THRESHOLD_SECS else "ok"
    return {
        "watcher_alive_at": alive_at.isoformat().replace("+00:00", "Z"),
        "watcher_age_secs": round(age_secs, 1) if age_secs is not None else None,
        "watcher_status": status,
    }


def build_stale_warning(age_secs: float) -> str:
    """Short human-readable warning for query tool responses.

    Format kept under 120 chars so it fits on one terminal line.
    """
    minutes = int(age_secs) // 60
    secs = int(age_secs) % 60
    if minutes > 0:
        age_str = f"{minutes}m{secs}s"
    else:
        age_str = f"{secs}s"
    return (
        f"{_WARNING_PREFIX} scry watcher may be stopped "
        f"(last heartbeat {age_str} ago). "
        "Index may be behind disk. Run `scry_surface` to re-index, "
        "or restart the daemon."
    )
