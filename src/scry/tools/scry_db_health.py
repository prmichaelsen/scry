"""scry_db_health MCP tool — sqlite integrity probe with lock/corruption split."""
from __future__ import annotations

import sqlite3

from scry.config import get_db_readonly
from scry.tools._common import serialize
from scry.tools._staleness import INDEX_STALE_THRESHOLD_SECS, index_status_fields, watcher_status_fields


_TRANSIENT_FRAGMENTS = ("database is locked", "disk i/o error")
_HARD_CORRUPTION_FRAGMENTS = (
    "file is not a database",
    "database disk image is malformed",
    "not a database",
    "malformed",
)

# All FTS5 virtual tables — probed after integrity_check to catch vtable
# constructor failures that only surface at query time.
_FTS_TABLES = [
    "scry__doc_fts",
    "scry__doc_tag_fts",
    "scry__doc_seeded_question_fts",
    "scry__anchor_fts",
    "scry__bind_fts",
    "scry__file_fts",
]


def _classify_open_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if any(f in msg for f in _TRANSIENT_FRAGMENTS):
        return "locked"
    if any(f in msg for f in _HARD_CORRUPTION_FRAGMENTS):
        return "corrupt"
    return "corrupt"


async def scry_db_health() -> str:
    """Probe the scry project database and report health.

    Designed for substrate code (e.g. reflection's `wake.py` auto-restore
    loop) that needs to distinguish actual corruption from transient WAL
    write-lock contention. The same scry-mcp connection primitives are
    used as for every other tool — long `busy_timeout`, WAL journal mode,
    retry semantics — so a healthy-but-busy DB will not be reported as
    corrupt.

    Returns JSON with these fields:

      status           "ok" | "corrupt" | "locked" | "stale"
      integrity        result of `PRAGMA integrity_check` (string), or
                       null when the probe could not run (e.g. locked)
      fts_probe        "ok" | "failed" | null — null means integrity_check
                       did not pass (probe was not reached). "failed" sets
                       status="corrupt". Run `scry repair --fts` or
                       `scry_repair_fts` to rebuild the FTS tables.
      fts_probe_error  "table_name: error" when fts_probe="failed";
                       null otherwise
      doc_count        integer row count of `scry__doc`, or null when the
                       table does not exist yet (fresh / unmigrated DB)
      doc_count_error  populated when doc_count is null and the count
                       query failed for a known-benign reason (table
                       missing); null otherwise
      db_path          absolute path to the project.db file probed
      error            string explanation when status != "ok"; null otherwise
      watcher_alive_at ISO-8601 UTC string of the daemon's last heartbeat,
                       or null when no daemon is running (heartbeat file
                       absent). The daemon writes this every 30 s.
      watcher_age_secs seconds since watcher_alive_at (float), or null
      watcher_status   "ok" | "stale" | "absent"
                         ok:     daemon is running and recently active
                         stale:  heartbeat not updated for > 120 s
                                 (daemon alive but watcher likely stopped)
                         absent: no heartbeat file found (daemon not running)
      index_alive_at   ISO-8601 UTC string of the last DB write by the
                       _writer_loop, or null when no index write has
                       occurred this daemon session.
      index_age_secs   seconds since index_alive_at (float), or null
      index_status     "ok" | "stale" | "absent"
                         ok:     index was written recently
                         stale:  no DB write for > 600 s while the watcher
                                 heartbeat is fresh — the write path may
                                 have stalled; restart the daemon
                         absent: no index_heartbeat file yet (normal on a
                                 fresh daemon start before the first write)

    Status semantics for substrate decisions:

      status="ok"      DB is healthy. Do not quarantine.
      status="locked"  DB is healthy but contended. Do NOT quarantine;
                       retry the probe on the next wake. Substrate code
                       that conflates this with corruption causes the
                       Group-C cascade described in the May 2026
                       diagnostic.
      status="corrupt" DB failed `PRAGMA integrity_check` or could not
                       be opened as a SQLite database at all. Safe to
                       initiate auto-restore.
      status="stale"   DB is healthy but the watcher heartbeat is too old
                       (> 120 s), OR the watcher heartbeat is fresh but
                       the index has not been written for > 600 s (write
                       path stalled).  The index may be behind disk.
                       Restart the daemon or run `scry_surface` to
                       re-index.  Do NOT quarantine on stale — it is
                       not DB corruption.

    A status="ok" with doc_count=null and doc_count_error="no such
    table: scry__doc" is a fresh-and-unmigrated DB. Substrate should
    run migrations (or call `scry_surface`) rather than quarantine.
    """
    from scry.config import get_db_path, get_project_root

    project_root = get_project_root()
    db_path = get_db_path(project_root)
    watcher_fields = watcher_status_fields(project_root)
    index_fields = index_status_fields(project_root)
    payload: dict = {
        "status": "ok",
        "integrity": None,
        "fts_probe": None,
        "fts_probe_error": None,
        "doc_count": None,
        "doc_count_error": None,
        "db_path": str(db_path),
        "error": None,
        **watcher_fields,
        **index_fields,
    }

    try:
        conn = get_db_readonly()
    except sqlite3.OperationalError as exc:
        payload["status"] = _classify_open_error(exc)
        payload["error"] = str(exc)
        return serialize(payload)
    except Exception as exc:
        payload["status"] = "corrupt"
        payload["error"] = f"{type(exc).__name__}: {exc}"
        return serialize(payload)

    try:
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.DatabaseError as exc:
            # Covers both OperationalError (locked/io) and DatabaseError
            # ("file is not a database" / SQLITE_NOTADB from a corrupt or
            # non-SQLite file opened read-only).
            msg = str(exc).lower()
            if any(f in msg for f in _TRANSIENT_FRAGMENTS):
                payload["status"] = "locked"
                payload["error"] = str(exc)
                return serialize(payload)
            payload["status"] = "corrupt"
            payload["error"] = str(exc)
            return serialize(payload)

        if row is None:
            payload["status"] = "corrupt"
            payload["error"] = "PRAGMA integrity_check returned no row"
            return serialize(payload)

        integrity_value = row[0]
        payload["integrity"] = integrity_value
        if integrity_value != "ok":
            payload["status"] = "corrupt"
            payload["error"] = f"integrity_check: {integrity_value}"
            return serialize(payload)

        # Probe each FTS table. PRAGMA integrity_check covers B-tree pages
        # but does not exercise FTS5 vtable constructors. A vtable failure
        # only surfaces when the table is actually queried.
        for fts_table in _FTS_TABLES:
            try:
                conn.execute(f"SELECT count(*) FROM {fts_table}").fetchone()
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "no such table" in msg:
                    # Fresh / unmigrated DB — not corrupt.
                    continue
                payload["status"] = "corrupt"
                payload["fts_probe"] = "failed"
                payload["fts_probe_error"] = f"{fts_table}: {exc}"
                payload["error"] = (
                    f"FTS vtable failure on {fts_table}: {exc}. "
                    "Run `scry repair --fts` or `scry_repair_fts` to rebuild."
                )
                return serialize(payload)
        payload["fts_probe"] = "ok"

        try:
            count_row = conn.execute("SELECT count(*) FROM scry__doc").fetchone()
            payload["doc_count"] = int(count_row[0]) if count_row else 0
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "no such table" in msg:
                # Fresh / unmigrated DB. Not corruption — substrate should
                # migrate, not quarantine.
                payload["doc_count_error"] = str(exc)
            elif any(f in msg for f in _TRANSIENT_FRAGMENTS):
                payload["status"] = "locked"
                payload["error"] = str(exc)
            else:
                payload["status"] = "corrupt"
                payload["error"] = str(exc)

        # Upgrade to "stale" if DB is healthy but watcher heartbeat is old.
        # Only overrides "ok" — corrupt/locked take priority.
        if payload["status"] == "ok" and watcher_fields["watcher_status"] == "stale":
            age = watcher_fields.get("watcher_age_secs") or 0
            payload["status"] = "stale"
            payload["error"] = (
                f"Watcher heartbeat is {round(age)}s old (threshold: 120s). "
                "The daemon is alive but may have stopped indexing. "
                "Index may be behind disk. Restart the daemon or run "
                "`scry_surface` to re-index. Do NOT quarantine — "
                "this is not DB corruption."
            )

        # Upgrade to "stale" if watcher heartbeat is fresh but the index
        # write path has been silent for too long — the _writer_loop may
        # have stalled.  Requires both: watcher ok (daemon alive) AND
        # index stale (write path silent > INDEX_STALE_THRESHOLD_SECS).
        if (
            payload["status"] == "ok"
            and watcher_fields["watcher_status"] == "ok"
            and index_fields["index_status"] == "stale"
        ):
            index_age = index_fields.get("index_age_secs") or 0
            payload["status"] = "stale"
            payload["error"] = (
                f"Index write path appears stalled: last DB write was "
                f"{round(index_age)}s ago (threshold: {INDEX_STALE_THRESHOLD_SECS}s) "
                "while the watcher heartbeat is fresh. "
                "The daemon is alive but the _writer_loop may not be "
                "processing file events. "
                "Restart the daemon or run `scry_surface` to re-index. "
                "Do NOT quarantine — this is not DB corruption."
            )

        return serialize(payload)
    finally:
        try:
            conn.close()
        except Exception:
            pass
