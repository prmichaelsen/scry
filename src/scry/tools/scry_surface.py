"""scry_surface MCP tool — batch reindex from disk.

C4: Surface is now executed by the daemon (owns the write connection).
The tool sends a "surface" request to the daemon via the Unix socket.
"""
from __future__ import annotations

from scry.tools._common import serialize


async def scry_surface(force: bool = False, path: str | None = None) -> str:
    """Rebuild the DB from disk markers. Use after git pull, bulk file moves,
    or if query results seem stale. The file watcher handles live indexing —
    only call this for full re-scans.

    Walks all project files, parses @scry.* markers, upserts to DB.
    Idempotent. Uses content-hash dedup.

    Args:
        force: If true, hard-deletes records whose files no longer exist —
               both soft-deleted docs and orphaned file-body rows (so
               scry_grep stops returning deleted files). Reported via
               force_deleted and body_pruned. If false (default), sets
               missing_since on docs and warns.
        path: Optional scope, relative to project root.
              None (default) — full corpus walk. Current behavior, unchanged.
              <file> — re-index exactly that one file.
              <directory> — re-index every file under that directory, recursively.
              If path does not exist on disk, returns a clear error.
              Scoped reconciliation: flagged_missing, misplaced_doc warnings, and
              force-deletes are all scoped to the path — docs outside the scope
              are never flagged as missing.

    Returns JSON with counts per marker type, any warnings, and a scope field
    echoing the path argument (null for a full walk).
    """
    try:
        from scry.daemon.client import connect_or_spawn
        client = connect_or_spawn()
        result = client.call("surface", {"force": force, "path": path})
        return serialize(result)
    except Exception as exc:
        return serialize({"error": str(exc), "scope": path})
