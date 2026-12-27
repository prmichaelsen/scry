"""Cheap incremental sweep for the periodic rescan (v0.52.4).

``surface()`` is correct but expensive on very large trees: it resolves
every path, evaluates .gitignore/.scryignore per file, and builds a
``pathlib.Path`` per entry.  On a ~34k-file project that costs about as
long as the 60 s periodic-rescan interval, so the writer thread never
idles (daemon at ~97 % CPU).

``sweep()`` keeps the same guarantee -- a marker change in a path with no
inotify watch is indexed within one interval -- at a fraction of the cost:

  1. one ``os.scandir`` walk, plain-string paths, one ``stat`` per file;
  2. compare that mtime with the ``scry__file.last_modified`` cache;
  3. only files whose mtime differs go through the ignore checks and
     ``reindex_file()`` (the same call ``surface()`` makes).

It prunes the same things ``surface()`` prunes (dot-directories,
``EXCLUDED_DIRS``, ``scan_exclude_dirs``, ``exclude_filenames``) and does
not follow directory symlinks.  It does not ``resolve()`` anything.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from scry.config import (
    EXCLUDED_DIRS,
    get_body_config,
    get_link_fix_config,
    get_marker_scopes,
    get_scan_exclude_dirs,
    get_scan_exclude_subdir_names,
    get_scan_project_dirs,
    project_child_roots,
    get_watch_exclude_filenames,
)

_BATCH_SIZE = 50


def _load_cache(conn: sqlite3.Connection) -> dict[str, float]:
    cache: dict[str, float] = {}
    try:
        rows = conn.execute("SELECT path, last_modified FROM scry__file").fetchall()
    except sqlite3.OperationalError:
        return cache
    for r in rows:
        try:
            cache[r[0]] = float(r[1])
        except (TypeError, ValueError):
            pass
    return cache


def _row_paths(conn: sqlite3.Connection) -> list[str]:
    try:
        return [r[0] for r in conn.execute("SELECT path FROM scry__file").fetchall()]
    except sqlite3.OperationalError:
        return []


def _ignored(fp: Path, root: Path, spec_cache: dict[Path, tuple[Any, Any]]) -> bool:
    """True if *fp* matches a .gitignore/.scryignore in any ancestor dir.

    Called only for files whose mtime changed, so the per-call cost does not
    matter; ancestor specs are memoised for the duration of one sweep.
    """
    from scry.service.surface import _load_gitignore_spec, _load_scryignore_spec

    d = fp.parent
    while True:
        if d not in spec_cache:
            spec_cache[d] = (_load_gitignore_spec(d), _load_scryignore_spec(d))
        for spec in spec_cache[d]:
            if spec is None:
                continue
            try:
                if spec.match_file(str(fp.relative_to(d))):
                    return True
            except ValueError:
                pass
        if d == root or d.parent == d:
            return False
        d = d.parent


def sweep(
    conn: sqlite3.Connection,
    project_root: Path,
    roots: Iterable[str],
) -> dict[str, int]:
    """Index changed files under *roots* (paths relative to *project_root*).

    Returns counts: ``checked``, ``changed``, ``flagged_missing``, ``healed``,
    ``rows_pruned``.
    """
    root = Path(project_root)
    body_cfg = get_body_config(root)
    scopes = get_marker_scopes(root)
    lf_cfg = get_link_fix_config(root)
    scan_excl = get_scan_exclude_dirs(root)
    scan_names = get_scan_exclude_subdir_names(root)
    project_dirs = get_scan_project_dirs(root)
    child_roots = project_child_roots(root, project_dirs) if project_dirs else []
    excl_names = get_watch_exclude_filenames(root)
    cache = _load_cache(conn)
    row_paths = _row_paths(conn)

    from scry.service.surface import (
        _file_doc_ids,
        prune_gone_file_rows,
        reindex_file,
    )

    root_s = str(root)
    visited: set[str] = set()
    spec_cache: dict[Path, tuple[Any, Any]] = {}
    checked = changed = pending = 0
    swept_prefixes: list[str] = []

    def _is_scan_excluded(rel: str) -> bool:
        # scan_project_dirs is an explicit opt-in that wins over exclusions
        # (including the watch-exclude fallback when scan_exclude_dirs is unset).
        if any(rel.startswith(pd + "/") for pd in project_dirs):
            return False
        for e in scan_excl:
            if rel == e or rel.startswith(e + "/"):
                return True
        return False

    # scan_project_dirs: each child is its own project root (own ignore
    # files, parent's ignore rules not consulted); the container itself is
    # never walked as a plain tree.
    tops = sorted((set(r.strip("/") for r in roots) - project_dirs) | set(child_roots))
    # A root inside another root is walked with its parent; walking it again
    # would stat every file twice.
    tops = [
        t for t in tops
        if t in child_roots or not any(o != t and o and t.startswith(o + "/") for o in tops)
    ]
    child_set = set(child_roots)
    for top in tops:
        if not top or _is_scan_excluded(top):
            continue
        if not os.path.isdir(os.path.join(root_s, top)):
            continue
        floor = root / top if top in child_set else root
        swept_prefixes.append(top)
        stack = [top]
        while stack:
            rel_dir = stack.pop()
            try:
                it = os.scandir(os.path.join(root_s, rel_dir))
            except OSError:
                continue
            with it:
                for entry in it:
                    name = entry.name
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    rel = rel_dir + "/" + name
                    if is_dir:
                        if (
                            name.startswith(".")
                            or name in EXCLUDED_DIRS
                            or name in scan_names
                            or rel in project_dirs
                            or _is_scan_excluded(rel)
                        ):
                            continue
                        stack.append(rel)
                        continue
                    if name in excl_names:
                        continue
                    try:
                        if not entry.is_file():  # follows file symlinks
                            continue
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    checked += 1
                    visited.add(rel)
                    if cache.get(rel) == mtime:
                        continue
                    fp = root / rel
                    if _ignored(fp, floor, spec_cache):
                        continue
                    try:
                        reindex_file(
                            conn,
                            fp,
                            root,
                            _commit=False,
                            _body_config=body_cfg,
                            _marker_scopes=scopes,
                            _link_fix_config=lf_cfg,
                        )
                        # mtime stub, stored as str() so float(str(x)) == x
                        # (same convention as surface()).
                        conn.execute(
                            """INSERT INTO scry__file(path, doc_id, body, content_hash, last_modified)
                               VALUES (?, NULL, '', '', ?)
                               ON CONFLICT(path) DO UPDATE SET last_modified = excluded.last_modified""",
                            (rel, str(mtime)),
                        )
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        pending = 0
                        continue
                    changed += 1
                    pending += 1
                    if pending >= _BATCH_SIZE:
                        conn.commit()
                        pending = 0

    # Flag docs under swept roots whose file is gone (soft delete, as surface()).
    flagged = 0
    now = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for prefix in swept_prefixes:
        try:
            rows = conn.execute(
                "SELECT id, current_path FROM scry__doc "
                "WHERE missing_since IS NULL AND current_path LIKE ?",
                (prefix + "/%",),
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        for r in rows:
            cp = r[1]
            if cp and cp not in visited and not os.path.exists(os.path.join(root_s, cp)):
                conn.execute(
                    "UPDATE scry__doc SET missing_since = ? WHERE id = ?", (now, r[0])
                )
                flagged += 1
                pending += 1
    # Heal docs flagged missing whose file is on disk (e.g. flagged by a full
    # surface() while their tree was scan-excluded; the mtime cache then skips
    # them, so reindex_file never clears the flag).  Only while the file still
    # holds the id: a row retired because its id was replaced stays flagged.
    healed = 0
    ids_in_file: dict[str, "set[str] | None"] = {}
    for prefix in swept_prefixes:
        try:
            rows = conn.execute(
                "SELECT id, current_path FROM scry__doc "
                "WHERE missing_since IS NOT NULL AND current_path LIKE ?",
                (prefix + "/%",),
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        for r in rows:
            cp = r[1]
            if cp not in visited:
                continue
            if cp not in ids_in_file:
                ids_in_file[cp] = _file_doc_ids(root / cp, root)
            ids = ids_in_file[cp]
            if ids is None or r[0] in ids:
                conn.execute("UPDATE scry__doc SET missing_since = NULL WHERE id = ?", (r[0],))
                healed += 1
                pending += 1
    if pending:
        conn.commit()
    # Drop rows of files that are gone, anywhere in the index (not only under
    # the swept roots).  Files the walk just saw are known to exist.
    pruned = prune_gone_file_rows(
        conn, root, [p for p in row_paths if p not in visited]
    )
    return {
        "checked": checked,
        "changed": changed,
        "flagged_missing": flagged,
        "healed": healed,
        "rows_pruned": pruned,
    }
