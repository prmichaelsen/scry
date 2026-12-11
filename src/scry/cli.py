"""scry CLI dispatcher (installed by the `scry-mcp` distribution).

  scry            run the MCP server (default; what Claude calls)
  scry init       scaffold a `.scry/` dir in CWD
  scry surface    one-shot batch reindex (no server, no watcher)
  scry version    print the package version
  scry --help
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scry import __version__


def _cmd_serve() -> int:
    from scry.server import run_server
    run_server()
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
    return 0


def _cmd_surface(args: argparse.Namespace) -> int:
    from scry.config import get_db, get_project_root
    from scry.service.migration import run_migrations
    from scry.service.surface import surface

    root = get_project_root()
    conn = get_db()
    try:
        run_migrations(conn=conn)
        result = surface(
            conn,
            project_root=root,
            force=args.force,
            rebuild=args.rebuild,
        )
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

    sub.add_parser("serve", help="Run the MCP server (default if no subcommand given).")
    sub.add_parser("version", help="Print the package version.")

    args = parser.parse_args(argv)
    if args.command is None or args.command == "serve":
        return _cmd_serve()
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
    if args.command == "version":
        return _cmd_version()
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
