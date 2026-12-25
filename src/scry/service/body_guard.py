"""Which files' text the index must never store.

``scry__file.body`` is readable by every MCP client (``scry_sql``,
``scry_grep``), so two classes of file never get a body:

- secret files, by path alone: anything under a ``secrets/`` or
  ``.secrets/`` directory, ``.env`` files and ``.dev.vars`` files.  This
  holds whatever the ignore files say.
- files matched by a ``.gitignore`` or ``.scryignore``.  The surface walk
  and the sweep already skip these; the watcher's event path calls
  ``reindex_file`` directly, so the rule is enforced where bodies are
  written.

``purge_forbidden_bodies`` removes text stored before the rule held.
"""

from __future__ import annotations

import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any

_SECRET_DIRS = frozenset({"secrets", ".secrets"})
_ENV_PREFIXES = (".env", ".dev.vars")
_ENV_TEMPLATES = (".example", ".sample", ".template")


def is_secret_path(rel_path: str) -> bool:
    """True when the path alone says the file holds credentials."""
    parts = rel_path.replace("\\", "/").lower().split("/")
    if any(p in _SECRET_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    if name.endswith(_ENV_TEMPLATES):
        return False
    return any(name == p or name.startswith(p + ".") for p in _ENV_PREFIXES)


@lru_cache(maxsize=4096)
def _parse_spec(path: str, mtime_ns: int, size: int) -> "Any | None":
    try:
        import pathspec

        lines = Path(path).read_text(errors="replace").splitlines()
        return pathspec.PathSpec.from_lines("gitwildmatch", lines)
    except Exception:
        return None


def _spec(path: Path) -> "Any | None":
    try:
        st = path.stat()
    except OSError:
        return None
    return _parse_spec(str(path), st.st_mtime_ns, st.st_size)


def is_ignored(rel_path: str, project_root: Path, project_dirs: "frozenset[str]") -> bool:
    """True if a .gitignore/.scryignore that governs the file matches it.

    Rules are read from the file's directory upwards.  The climb stops at
    the project root, at a symlinked directory, or at a child of a
    ``scan_project_dirs`` entry: a linked project follows its own ignore
    files, not the parent's (the parent usually ignores the whole
    ``agent/projects/`` folder).
    """
    parts = rel_path.replace("\\", "/").split("/")
    for depth in range(len(parts) - 1, -1, -1):
        d = project_root.joinpath(*parts[:depth])
        rel = "/".join(parts[depth:])
        for name in (".gitignore", ".scryignore"):
            spec = _spec(d / name)
            if spec is not None and spec.match_file(rel):
                return True
        if depth == 0:
            break
        if "/".join(parts[: depth - 1]) in project_dirs or d.is_symlink():
            break
    return False


def is_body_forbidden(
    rel_path: str, project_root: Path, project_dirs: "frozenset[str] | None" = None
) -> bool:
    if is_secret_path(rel_path):
        return True
    if project_dirs is None:
        from scry.config import get_scan_project_dirs

        project_dirs = get_scan_project_dirs(project_root)
    return is_ignored(rel_path, project_root, project_dirs)


def blank_body(conn: sqlite3.Connection, rel_path: str) -> int:
    """Empty the stored text of one file; the row (mtime stub) stays."""
    cur = conn.execute(
        "UPDATE scry__file SET body = '', content_hash = '' "
        "WHERE path = ? AND body != ''",
        (rel_path,),
    )
    return cur.rowcount


def purge_forbidden_bodies(
    conn: sqlite3.Connection, project_root: Path
) -> "tuple[int, int]":
    """Blank every stored body the rules forbid.

    Returns ``(secret_rows, ignored_rows)``.  Only paths are read, never
    bodies.  The caller commits.
    """
    from scry.config import get_scan_project_dirs

    project_dirs = get_scan_project_dirs(project_root)
    paths = [
        r[0]
        for r in conn.execute("SELECT path FROM scry__file WHERE body != ''").fetchall()
    ]
    secret = ignored = 0
    for p in paths:
        if is_secret_path(p):
            secret += blank_body(conn, p)
        elif is_ignored(p, project_root, project_dirs):
            ignored += blank_body(conn, p)
    return secret, ignored


def erase_free_space(conn: sqlite3.Connection) -> bool:
    """Remove deleted text from the database file itself.

    Rebuilds the FTS index (deletes there only add tombstones, the old terms
    stay in earlier segments), rewrites the file with VACUUM and truncates
    the WAL.  Returns False when a reader kept the WAL from being truncated.
    """
    conn.commit()
    conn.execute("PRAGMA secure_delete = ON")
    conn.execute("INSERT INTO scry__file_fts(scry__file_fts) VALUES('rebuild')")
    conn.commit()
    conn.execute("VACUUM")
    busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    return busy == 0
