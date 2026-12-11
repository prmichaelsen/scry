"""MCP server boot: register tools, run migrations, start watcher, run."""
from __future__ import annotations

import atexit
import sys
import threading
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from scry.config import BodyMode, MarkerMode, get_body_config, get_db_path, get_marker_mode, get_project_root
from scry.service.migration import run_migrations
from scry.service.watcher import ScryWatcher
from scry.tools import register_tools


def _rebuild_flag_watcher(db_path: Path) -> None:
    """Poll project.db.rebuild_flag every 2 s and clear it when found.

    When surface(rebuild=True) completes, it atomically swaps project.db.new
    into place and writes this flag. The MCP tools already open a fresh
    connection per call (via get_db()), so the new DB is used automatically on
    the next tool invocation. This watcher clears the flag and logs the event
    so the swap is auditable in the server stderr stream.
    """
    flag_path = db_path.parent / (db_path.name + ".rebuild_flag")
    while True:
        time.sleep(2)
        try:
            if flag_path.exists():
                flag_path.unlink()
                print(
                    "[scry server] rebuild flag detected — project.db swapped; "
                    "connections will use the new DB on next tool call.",
                    file=sys.stderr,
                    flush=True,
                )
        except OSError:
            pass


_D3_INLINE = """\
D3. Mark every created artifact. Every file a consumer creates
    should carry a @scry.entry marker with an ID minted through
    the implementation's mint surface — never invented. Marked
    files are reachable by meaning, tag, and question — not just
    path or content search."""

_D3_SIDECAR = """\
D3. Document every created artifact. This project uses sidecar mode:
    all @scry.* markers live in agent/scry/, never in source files.
    (Inline mode embeds markers directly in source; sidecar mode
    keeps source files clean by storing markers separately.)

    For every source file a consumer creates, write a corresponding
    @scry.entry marker in a markdown file under agent/scry/. Use the
    extras field with key "source" to reference the source file path
    (e.g. source: src/auth/middleware.ts). Marked files are reachable
    by meaning, tag, and question — not just path or content search.

    When renaming or moving a source file, update extras.source in
    its marker. When changing a file's contents, ensure its sidecar
    marker still applies and update if out of date."""


_OFF_INSTRUCTIONS = """\
Scry indexes file content for fast full-text search. This project
runs in marker-off mode: no @scry.* markers are read or written.

- Use scry_grep to search file content across the project.
- No markers, no minting, no stamping.
- scry_surface re-scans the project if results seem stale.
- scry_db_health reports index status."""


def _build_instructions(marker_mode: MarkerMode) -> str:
    if marker_mode == "off":
        return _OFF_INSTRUCTIONS
    d3 = _D3_SIDECAR if marker_mode == "sidecar" else _D3_INLINE
    return f"""\
Scry indexes structured @scry.* markers from source files into a
queryable knowledge graph. Markers carry artifact identity, metadata,
and traceability between artifacts.

Operating discipline for consumers:

D1. Orient first. Before reading files, traversing directories, or
    running text search, query scry. Index queries are cheap and
    ranked; many small queries is the expected access pattern.

D2. On unexpected failure, search for a prior lesson before
    attempting a fix. A prior consumer may have already recorded
    the cause. Skipping this search is how the same mistake is
    solved twice.

{d3}

D4. Author marker fields for the queries that will hit them.
    Summary leads with prose and ends with an "Also:" keyword
    cluster. Tags carry both classifier and bare-keyword forms.
    Applies is verb-shaped. Seeded_questions carry both full
    questions and short fragment queries.

D5. Use @scry.bind to connect implementations to the artifacts
    they fulfill — spec requirements, lessons addressed, design
    decisions applied. Bindings make the knowledge graph
    bidirectional.

Full operating-discipline reference: scry-spec, "Recommended
Operating Discipline" section.

Mechanical notes: this server indexes in-file @scry.* markers into a
SQLite cache (project.db). Query via scry_sql (read-only SQL). All
marker IDs MUST be minted via scry_mint before writing — never invent
IDs. The mint response contains per-field instructions — follow them
exactly. The file watcher keeps the DB in sync with disk automatically.

Schema note: scry__doc has NO "tags" column and NO "seeded_questions"
column. Tags live in scry__doc_tag (join table: doc_id, tag). Seeded
questions live in scry__doc_seeded_question (doc_id, ordinal, question).
Tag join example:
  SELECT d.id, d.summary FROM scry__doc d
  JOIN scry__doc_tag t ON t.doc_id = d.id WHERE t.tag = 'topic:auth'
FTS example:
  SELECT d.id, d.summary FROM scry__doc d
  JOIN scry__doc_fts f ON f.id = d.id WHERE scry__doc_fts MATCH 'auth'"""


def run_server() -> None:
    from scry.cli import _ensure_scry_gitignore
    from scry.config import get_scry_dir

    marker_mode = get_marker_mode()
    body_mode: BodyMode = get_body_config().mode
    instructions = _build_instructions(marker_mode)
    mcp = FastMCP("scry", instructions=instructions)
    register_tools(mcp, marker_mode=marker_mode, body_mode=body_mode)

    # Keep the rebuildable cache (data/, runtime/) out of git even when
    # the server is pointed at a project that never ran `scry init`.
    _ensure_scry_gitignore(get_scry_dir())

    # Run migrations and start the watcher in a background thread so
    # mcp.run() can accept connections immediately.  Under burst wake
    # load, run_migrations() can hold a 30-second SQLite exclusive lock
    # (executescript DDL) that exactly matches Claude Code's MCP connect
    # timeout, causing "scry: failed" on startup.  Moving the work off
    # the main thread lets the MCP handshake succeed while the DB
    # initialises.  For already-healthy DBs the background work
    # completes in milliseconds; for fresh installs or contended DBs the
    # MCP server stays reachable instead of timing out.
    _project_root = get_project_root()
    _db_path = get_db_path()

    def _startup_work() -> None:
        try:
            run_migrations()
            watcher = ScryWatcher(_project_root, _db_path)
            watcher.start()
            atexit.register(watcher.stop)
            # Start the rebuild-flag watcher: detects when surface(rebuild=True)
            # has swapped in a new DB, clears the flag, and logs the event.
            threading.Thread(
                target=_rebuild_flag_watcher,
                args=(_db_path,),
                daemon=True,
                name="scry-rebuild-watcher",
            ).start()
        except Exception:
            import traceback
            traceback.print_exc()

    threading.Thread(target=_startup_work, daemon=True, name="scry-startup").start()

    mcp.run()
