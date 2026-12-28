"""scry CLI dispatcher (installed by the `scry-mcp` distribution).

  scry            run the MCP server (default; what Claude calls)
  scry init       scaffold a `.scry/` dir in CWD
  scry surface    one-shot batch reindex (no server, no watcher)
  scry prune-docs delete listed doc rows that have no file
  scry version    print the package version
  scry --help
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scry import __version__
from scry.discipline import SCRY_MD


def _cmd_serve() -> int:
    from scry.server import run_server
    run_server()
    return 0


def _cmd_serve_daemon() -> int:
    """Run the scry daemon in the foreground (called by spawned subprocess)."""
    from scry.daemon.server import DaemonServer
    server = DaemonServer()
    try:
        server.start()
    except RuntimeError as exc:
        print(f"scry daemon: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_daemon_start() -> int:
    """Spawn the daemon in the background (idempotent)."""
    from scry.daemon.client import connect_or_spawn
    try:
        client = connect_or_spawn()
        info = client.ping()
        print(f"daemon up (pid {info.get('pid')}, v{info.get('version')})")
    except Exception as exc:
        print(f"daemon failed to start: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_daemon_stop() -> int:
    """Send SIGTERM to the daemon process."""
    import signal as _signal
    from scry.daemon.client import get_daemon_lock_path
    from scry.config import get_project_root
    lock_path = get_daemon_lock_path(get_project_root())
    if not lock_path.exists():
        print("daemon not running (no lock file)")
        return 0
    try:
        pid = int(lock_path.read_text().strip())
    except (OSError, ValueError) as exc:
        print(f"could not read daemon pid: {exc}", file=sys.stderr)
        return 1
    try:
        import os as _os
        _os.kill(pid, _signal.SIGTERM)
        print(f"sent SIGTERM to daemon pid {pid}")
    except (ProcessLookupError, PermissionError) as exc:
        print(f"could not stop daemon: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_daemon_ping() -> int:
    """Check if the daemon is running and print version/pid."""
    from scry.daemon.client import connect_or_spawn
    try:
        client = connect_or_spawn()
        info = client.ping()
        print(f"daemon up (pid {info.get('pid')}, v{info.get('version')})")
    except Exception as exc:
        print(f"daemon not reachable: {exc}", file=sys.stderr)
        return 1
    return 0


_LOCAL_GITIGNORE = """\
# scry runtime + cache — fully reconstructable from disk, do not commit.
data/
runtime/
"""


def _ensure_scry_gitignore(
    scry_dir: Path,
    target: Path | None = None,
    created: list[str] | None = None,
    preserved: list[str] | None = None,
) -> None:
    """Write .scry/.gitignore if absent. Ignores the rebuildable cache
    (data/, runtime/) while keeping config.toml and scripts/ committable."""
    local_gi = scry_dir / ".gitignore"
    if local_gi.exists():
        if preserved is not None and target is not None:
            preserved.append(str(local_gi.relative_to(target)))
        return
    local_gi.parent.mkdir(parents=True, exist_ok=True)
    local_gi.write_text(_LOCAL_GITIGNORE, encoding="utf-8")
    if created is not None and target is not None:
        created.append(str(local_gi.relative_to(target)))


def _write_scry_md(scry_dir: Path, target: Path, created: list[str], preserved: list[str]) -> None:
    """Write .scry/SCRY.md from the canonical discipline text (always regenerated)."""
    scry_md_path = scry_dir / "SCRY.md"
    new_content = SCRY_MD
    if scry_md_path.exists() and scry_md_path.read_text(encoding="utf-8") == new_content:
        preserved.append(".scry/SCRY.md")
    else:
        scry_md_path.write_text(new_content, encoding="utf-8")
        created.append(".scry/SCRY.md")


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path).resolve()
    target.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    preserved: list[str] = []

    def ensure_dir(p: Path, label: str | None = None) -> None:
        rel = label or (str(p.relative_to(target)) + "/")
        if p.exists():
            preserved.append(rel)
        else:
            p.mkdir(parents=True)
            created.append(rel)

    scry_dir = target / ".scry"
    ensure_dir(scry_dir, ".scry/")
    ensure_dir(scry_dir / "data")
    ensure_dir(scry_dir / "runtime")
    ensure_dir(scry_dir / "scripts")

    _ensure_scry_gitignore(scry_dir, target, created, preserved)
    _write_scry_md(scry_dir, target, created, preserved)

    print(f"Initialized scry in {target}")
    if created:
        print("  created:")
        for c in created:
            print(f"    + {c}")
    if preserved:
        print("  already present:")
        for p in preserved:
            print(f"    · {p}")
    print()
    print("Optional: add `*.scratch.md` to your project .gitignore to honor")
    print("the ephemeral-doc convention (filename → ephemeral=1 in cache).")
    print()
    print("Add this to your MCP client config:")
    print(json.dumps({
        "mcpServers": {
            "scry": {"command": "scry"}
        }
    }, indent=2))

    # Offer to append @.scry/SCRY.md to CLAUDE.md
    claude_md = target / "CLAUDE.md"
    if claude_md.exists():
        existing = claude_md.read_text(encoding="utf-8")
        if "@.scry/SCRY.md" in existing:
            print("CLAUDE.md already includes @.scry/SCRY.md — no change needed.")
        else:
            should_append = getattr(args, "yes", False)
            if not should_append and sys.stdin.isatty():
                print("CLAUDE.md found. Append `@.scry/SCRY.md` to load scry's")
                print("operating discipline into every agent session? [y/N] ", end="", flush=True)
                reply = sys.stdin.readline().strip().lower()
                should_append = reply == "y"
            if should_append:
                suffix = "" if existing.endswith("\n") else "\n"
                claude_md.write_text(existing + suffix + "\n@.scry/SCRY.md\n", encoding="utf-8")
                print("  Appended @.scry/SCRY.md to CLAUDE.md.")
            else:
                print()
                print("To load scry's operating discipline into every agent session,")
                print("add this line to your CLAUDE.md:")
                print("  @.scry/SCRY.md")
    else:
        print("No CLAUDE.md found. To load scry's operating discipline into")
        print("every agent session, add this to your agent instructions file:")
        print("  @.scry/SCRY.md")

    return 0


def _daemon_owns_index(root: Path) -> bool:
    """Return True if a scry daemon holds the exclusive lock on daemon.lock.

    Uses fcntl.flock(LOCK_EX|LOCK_NB) to test lock ownership without
    disturbing the running daemon.  Returns False on any OS error so
    the guard degrades safely when the lock file is unreadable.

    Thread safety: opens a fresh file descriptor; does not interfere with
    any existing flock held by the current process via a different fd.
    """
    import fcntl as _fcntl
    import os as _os

    from scry.daemon.client import get_daemon_lock_path

    lock_path = get_daemon_lock_path(root)
    if not lock_path.exists():
        return False
    try:
        fd = _os.open(str(lock_path), _os.O_RDONLY)
    except OSError:
        return False
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        # Acquired the lock → no daemon running (immediately release).
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        return False
    except (IOError, OSError):
        # Lock is held by another process → daemon is running.
        return True
    finally:
        try:
            _os.close(fd)
        except OSError:
            pass


def _cmd_surface(args: argparse.Namespace) -> int:
    from scry.config import get_db, get_project_root
    from scry.service.migration import run_migrations
    from scry.service.surface import RebuildAbortedError, surface

    root = get_project_root()

    # Daemon ownership guard: refuse to write the index while a daemon owns
    # it.  Running `scry surface` alongside a live daemon is unsafe:
    #   - Non-rebuild mode: two writers contend on the same WAL.
    #   - Rebuild mode: the CLI swaps in a new DB; the daemon keeps writing
    #     to the old (now-unlinked) inode, and the new DB is served to all
    #     readers — including the daemon's own clients — immediately.
    # Use the daemon to surface instead, or stop it first with
    # `scry daemon stop`.
    if _daemon_owns_index(root):
        print(
            "scry surface: daemon is running and owns the index.\n"
            "Use the daemon to surface (it indexes continuously) or stop\n"
            "it first with `scry daemon stop`, then re-run surface.",
            file=sys.stderr,
        )
        return 1

    conn = get_db()
    try:
        run_migrations(conn=conn)
        result = surface(
            conn,
            project_root=root,
            force=args.force,
            rebuild=args.rebuild,
        )
    except RebuildAbortedError as exc:
        print(f"scry surface: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(result, indent=2, default=str))
    return 0


def _cmd_scrub(args: argparse.Namespace) -> int:
    import json
    from scry.service.scrub import scrub
    result = scrub(include_agent=args.include_agent)
    print(json.dumps(result, indent=2))
    return 0 if "error" not in result else 1


def _cmd_repair(args: argparse.Namespace) -> int:
    from scry.config import get_db
    from scry.service.migration import run_migrations
    from scry.service.repair import repair_fts

    conn = get_db()
    try:
        run_migrations(conn=conn)
        result = repair_fts(conn=conn)
    finally:
        conn.close()
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


def _cmd_links_check(args: argparse.Namespace) -> int:
    """scry links check [PATH...] — dry-run link check, prints findings."""
    from scry.config import get_db_readonly, get_project_root
    from scry.service.link_checker import check_all_links_dry

    root = get_project_root()
    conn = get_db_readonly()
    try:
        paths: "list[str] | None" = args.paths if args.paths else None
        findings = check_all_links_dry(conn, root, paths)
    finally:
        conn.close()

    for f in findings:
        # Format: path:line:  KIND  [id] → ...
        print(f"{f.source_path}:{f.line_no}: {f.kind:<10} {f.message}")

    if findings:
        stale = sum(1 for f in findings if f.kind == "STALE")
        dangling = sum(1 for f in findings if f.kind == "DANGLING")
        ambiguous = sum(1 for f in findings if f.kind == "AMBIGUOUS")
        parts = []
        if stale:
            parts.append(f"{stale} stale")
        if dangling:
            parts.append(f"{dangling} dangling")
        if ambiguous:
            parts.append(f"{ambiguous} ambiguous")
        print(f"\n{len(findings)} finding(s): {', '.join(parts)}", file=__import__('sys').stderr)
        return 1

    return 0


def _cmd_links_fix(args: argparse.Namespace) -> int:
    """scry links fix [PATH...] — rewrite stale link targets in-place."""
    from scry.config import get_db, get_project_root
    from scry.service.migration import run_migrations
    from scry.service.link_fixer import fix_links

    root = get_project_root()
    conn = get_db()
    try:
        run_migrations(conn=conn)
        paths: "list[str] | None" = args.paths if args.paths else None
        result = fix_links(conn, root, paths)
        conn.commit()
    finally:
        conn.close()

    for r in result.rewrites:
        print(
            f"{r.source_path}:{r.line_no}: FIXED"
            f"      [{r.target_id}] → ({r.new_target})"
        )

    total = result.fixed
    skipped = result.skipped_hash_mismatch + result.skipped_dangling + result.skipped_ambiguous
    parts = [f"{total} rewrite(s)"]
    if result.skipped_hash_mismatch:
        parts.append(f"{result.skipped_hash_mismatch} skipped (hash changed)")
    if result.skipped_dangling:
        parts.append(f"{result.skipped_dangling} skipped (dangling)")
    if result.skipped_ambiguous:
        parts.append(f"{result.skipped_ambiguous} skipped (ambiguous)")
    print(f"\n{', '.join(parts)}", file=sys.stderr)

    return 0 if total >= 0 else 1


def _cmd_purge_bodies(args: argparse.Namespace) -> int:
    """Blank stored text of secret and ignored files; print counts only."""
    import sqlite3

    from scry.config import get_db_path, get_project_root
    from scry.service.body_guard import erase_free_space, purge_forbidden_bodies

    root = get_project_root(Path(args.path).resolve())
    db = get_db_path(root)
    if not db.is_file():
        print(f"scry purge-bodies: no index at {db}", file=sys.stderr)
        return 1
    conn = sqlite3.connect(db, timeout=120)
    try:
        conn.execute("PRAGMA secure_delete = ON")
        secret, ignored = purge_forbidden_bodies(conn, root)
        conn.commit()
        print(f"blanked: {secret} secret file(s), {ignored} ignored file(s)")
        if args.no_vacuum:
            return 0
        if not erase_free_space(conn):
            print(
                "scry purge-bodies: WAL still in use; stop the daemon and run again",
                file=sys.stderr,
            )
            return 1
        print("rebuilt the text index, vacuumed, truncated the WAL")
    finally:
        conn.close()
    return 0


def _cmd_prune_docs(args: argparse.Namespace) -> int:
    """Delete the listed doc rows that have no file; print counts as JSON."""
    import sqlite3

    from scry.config import get_db_path, get_project_root
    from scry.service.prune import prune_docs, read_ids_file

    db = get_db_path(get_project_root(Path(args.path).resolve()))
    if not db.is_file():
        print(f"scry prune-docs: no index at {db}", file=sys.stderr)
        return 1
    try:
        ids = read_ids_file(Path(args.ids_file))
    except (OSError, UnicodeError) as exc:
        print(f"scry prune-docs: cannot read ids file: {exc}", file=sys.stderr)
        return 1
    try:
        result = prune_docs(db, ids, dry_run=args.dry_run)
    except sqlite3.Error as exc:
        print(
            f"scry prune-docs: {exc}. Batches already committed stay deleted; "
            "run it again to finish.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, indent=2))
    return 0


def _cmd_version() -> int:
    print(__version__)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scry",
        description="Marker-indexed SQL cache MCP server (scry-mcp package).",
    )
    parser.add_argument("--version", action="version", version=f"scry {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_init = sub.add_parser("init", help="Scaffold a .scry/ dir in the current project.")
    p_init.add_argument("path", nargs="?", default=".", help="Project directory (default: cwd).")
    p_init.add_argument(
        "--yes", "-y",
        action="store_true",
        default=False,
        help="Non-interactive: auto-append @.scry/SCRY.md to CLAUDE.md if present.",
    )

    p_surface = sub.add_parser("surface", help="One-shot batch reindex of the project tree.")
    p_surface.add_argument(
        "--force",
        action="store_true",
        help=(
            "Hard-delete records whose source file is gone AND bypass the "
            "mtime skip so every file is re-indexed from scratch."
        ),
    )
    p_surface.add_argument(
        "--rebuild", "-R",
        action="store_true",
        help=(
            "Build the new DB in project.db.new, then atomically swap it in. "
            "Safe to run alongside a live MCP server — project.db is never "
            "locked during the build. Combinable with --force."
        ),
    )

    p_scrub = sub.add_parser(
        "scrub",
        help="Strip @scry.* markers from tracked files and produce a clean git branch.",
    )
    p_scrub.add_argument(
        "--include-agent",
        action="store_true",
        default=False,
        help=(
            "Also scrub agent/** and AGENT.md files and remove the agent/ directory. "
            "By default these are skipped (they are local-only workspace files)."
        ),
    )

    p_repair = sub.add_parser(
        "repair",
        help="Repair the scry database index.",
    )
    p_repair.add_argument(
        "--fts",
        action="store_true",
        default=False,
        help=(
            "Rebuild all FTS (full-text search) tables from their source content tables. "
            "Safe when main tables (scry__doc, scry__anchor, etc.) are intact. "
            "Runs PRAGMA integrity_check first and exits with an error if the main "
            "tables are corrupt — use `scry surface --rebuild` in that case."
        ),
    )

    p_purge = sub.add_parser(
        "purge-bodies",
        help="Remove stored text of secret and gitignored/scryignored files.",
    )
    p_purge.add_argument("path", nargs="?", default=".", help="Project directory (default: cwd).")
    p_purge.add_argument(
        "--no-vacuum", action="store_true",
        help="Only blank the rows; deleted text stays in the database file.",
    )

    p_prune = sub.add_parser(
        "prune-docs",
        help="Delete the listed doc rows that have no file.",
    )
    p_prune.add_argument("path", nargs="?", default=".", help="Project directory (default: cwd).")
    p_prune.add_argument(
        "--ids-file", required=True,
        help="File with one doc id per line. Only listed rows with no file are deleted.",
    )
    p_prune.add_argument(
        "--dry-run", action="store_true",
        help="Print how many rows would be deleted and change nothing.",
    )

    sub.add_parser("serve", help="Run the MCP server (default if no subcommand given).")

    # Daemon management
    sub.add_parser("serve-daemon", help="Run the scry daemon in the foreground (internal use).")
    p_daemon = sub.add_parser("daemon", help="Manage the scry daemon.")
    daemon_sub = p_daemon.add_subparsers(dest="daemon_command")
    daemon_sub.add_parser("start", help="Spawn daemon in background and wait until ready.")
    daemon_sub.add_parser("stop", help="Stop the running daemon.")
    daemon_sub.add_parser("ping", help="Check if daemon is running.")

    sub.add_parser("version", help="Print the package version.")

    # links subcommand
    p_links = sub.add_parser("links", help="Markdown link checking and fixing.")
    links_sub = p_links.add_subparsers(dest="links_command")
    p_links_check = links_sub.add_parser(
        "check",
        help=(
            "Dry-run link check: print stale, dangling, and ambiguous links; "
            "exit non-zero if any. Writes nothing."
        ),
    )
    p_links_check.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help=(
            "Project-root-relative file paths to check. "
            "Without arguments, checks all indexed links."
        ),
    )
    p_links_fix = links_sub.add_parser(
        "fix",
        help=(
            "Rewrite stale link targets in-place using a compare-and-swap "
            "write. Dangling and ambiguous links are never touched."
        ),
    )
    p_links_fix.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help=(
            "Project-root-relative file paths to fix. "
            "Without arguments, fixes all indexed files with stale links."
        ),
    )

    args = parser.parse_args(argv)
    if args.command is None or args.command == "serve":
        return _cmd_serve()
    if args.command == "serve-daemon":
        return _cmd_serve_daemon()
    if args.command == "daemon":
        dc = getattr(args, "daemon_command", None)
        if dc == "start":
            return _cmd_daemon_start()
        if dc == "stop":
            return _cmd_daemon_stop()
        if dc == "ping":
            return _cmd_daemon_ping()
        p_daemon.print_help()
        return 2
    if args.command == "init":
        return _cmd_init(args)
    if args.command == "surface":
        return _cmd_surface(args)
    if args.command == "scrub":
        return _cmd_scrub(args)
    if args.command == "repair":
        if not args.fts:
            p_repair.print_help()
            return 2
        return _cmd_repair(args)
    if args.command == "purge-bodies":
        return _cmd_purge_bodies(args)
    if args.command == "prune-docs":
        return _cmd_prune_docs(args)
    if args.command == "version":
        return _cmd_version()
    if args.command == "links":
        lc = getattr(args, "links_command", None)
        if lc == "check":
            return _cmd_links_check(args)
        if lc == "fix":
            return _cmd_links_fix(args)
        p_links.print_help()
        return 2
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
