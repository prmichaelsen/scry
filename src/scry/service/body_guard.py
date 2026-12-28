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
from pathlib import Path

from scry.service.ignore import IgnoreRules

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


class _ProjectIgnore:
    """The scan's ignore decision for any indexed path of one project.

    Paths are the apparent ones stored in the index.  As in the walk, each
    child of a ``scan_project_dirs`` entry is its own ignore root, each
    ``watch_track_tree_dirs`` tree answers only to ignore files inside it, and
    a linked directory follows the ignore files of its target.  Decisions are
    remembered: use one instance per pass.
    """

    def __init__(self, project_root: Path, project_dirs: "frozenset[str]") -> None:
        from scry.config import get_watch_track_tree_dirs

        self._root = project_root
        self._project_dirs = project_dirs
        self._opt_in = get_watch_track_tree_dirs(project_root)
        self._rules: dict[Path, IgnoreRules] = {}
        # apparent dir -> (walk root, ignore root, real dir)
        self._dirs: dict[str, tuple[Path, Path, Path]] = {}

    def _dir(self, rel: str) -> "tuple[Path, Path, Path]":
        known = self._dirs.get(rel)
        if known is None:
            parent = rel.rpartition("/")[0]
            real = (self._root / rel).resolve()
            if not rel or parent in self._project_dirs:
                known = (real, real, real)
            else:
                walk_root, base, _ = self._dir(parent)
                if not real.is_relative_to(base):
                    base = walk_root if real.is_relative_to(walk_root) else real
                known = (walk_root, base, real)
            self._dirs[rel] = known
        return known

    def ignored(self, rel_path: str) -> bool:
        parent, _, name = rel_path.replace("\\", "/").rpartition("/")
        _, base, real = self._dir(parent)
        rules = self._rules.get(base)
        if rules is None:
            opt_in = self._opt_in if base == self._dir("")[0] else ()
            rules = self._rules[base] = IgnoreRules(base, opt_in)
        return rules.ignored((real / name).relative_to(base).as_posix())


def is_ignored(rel_path: str, project_root: Path, project_dirs: "frozenset[str]") -> bool:
    """True if the scan would skip the file because of an ignore file."""
    return _ProjectIgnore(project_root, project_dirs).ignored(rel_path)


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
    rules = _ProjectIgnore(project_root, project_dirs)
    secret = ignored = 0
    for p in paths:
        if is_secret_path(p):
            secret += blank_body(conn, p)
        elif rules.ignored(p):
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
