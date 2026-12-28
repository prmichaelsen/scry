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

The work is split in two so that the daemon's single writer thread is not
held for the length of a sweep.  ``plan_sweep()`` walks and compares and
writes nothing; ``SweepApply.steps()`` yields the writes as small units that
the writer runs between file events.  Each step re-reads the disk, because
events may have been indexed since the plan was made.  ``sweep()`` runs
both in the calling thread.
"""

from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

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

# Sizes of one writer step.  A file event waits behind at most one step.
_FILE_STEP = 5
_ROW_STEP = 50

# A paced walk rests after this much CPU time, and looks at the clock once
# per this many items.
_PACE_CHUNK_S = 0.05
_PACE_EVERY = 256


class Pacer:
    """Hold the calling thread to about *duty* of one core.

    A walk of ~90k files costs ~5 s of CPU.  Run without a pause it takes a
    whole core for that long, and a short CPU sample of the daemon that
    overlaps it reads ~100 % although the average is under 10 %.
    """

    def __init__(
        self,
        duty: float,
        wait: "Callable[[float], object]" = time.sleep,
        clock: "Callable[[], float]" = time.thread_time,
    ) -> None:
        self._rest_per_cpu_s = 1.0 / duty - 1.0
        self._wait = wait
        self._clock = clock
        self._mark = clock()
        self._items = 0

    def tick(self) -> None:
        """Count one item of work and rest if enough CPU has been used."""
        self._items += 1
        if self._items % _PACE_EVERY:
            return
        used = self._clock() - self._mark
        if used >= _PACE_CHUNK_S:
            self._wait(used * self._rest_per_cpu_s)
            self._mark = self._clock()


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


@dataclass
class SweepPlan:
    """What one sweep found to write.  Making it writes nothing."""

    checked: int = 0
    changed: list[str] = field(default_factory=list)  # paths from the project root
    missing: list[tuple[str, str]] = field(default_factory=list)  # (doc id, path)
    heal: list[tuple[str, str]] = field(default_factory=list)  # (doc id, path)
    gone_rows: list[str] = field(default_factory=list)


def plan_sweep(
    conn: sqlite3.Connection,
    project_root: Path,
    roots: Iterable[str],
    should_stop: "Callable[[], bool] | None" = None,
    pacer: "Pacer | None" = None,
) -> SweepPlan:
    """Find what changed under *roots* (paths relative to *project_root*).

    Only reads: *conn* may be read-only.  With a *pacer* the walk rests as it
    goes, and takes longer.
    """
    root = Path(project_root)
    scan_excl = get_scan_exclude_dirs(root)
    scan_names = get_scan_exclude_subdir_names(root)
    project_dirs = get_scan_project_dirs(root)
    child_roots = project_child_roots(root, project_dirs) if project_dirs else []
    excl_names = get_watch_exclude_filenames(root)
    cache = _load_cache(conn)
    row_paths = _row_paths(conn)

    from scry.service.surface import _file_doc_ids, _file_is_gone

    plan = SweepPlan()
    tick = pacer.tick if pacer is not None else lambda: None
    root_s = str(root)
    visited: set[str] = set()
    spec_cache: dict[Path, tuple[Any, Any]] = {}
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
            if should_stop is not None and should_stop():
                return SweepPlan()
            rel_dir = stack.pop()
            try:
                it = os.scandir(os.path.join(root_s, rel_dir))
            except OSError:
                continue
            with it:
                for entry in it:
                    tick()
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
                    plan.checked += 1
                    visited.add(rel)
                    if cache.get(rel) == mtime:
                        continue
                    if _ignored(root / rel, floor, spec_cache):
                        continue
                    plan.changed.append(rel)

    # Docs under swept roots: whose file is gone (to be flagged missing, as
    # surface() does), and flagged ones whose file is on disk (flagged by a
    # full surface() while their tree was scan-excluded; the mtime cache then
    # skips them, so reindex_file never clears the flag).  A flag is cleared
    # only while the file still holds the id: a row retired because its id was
    # replaced stays flagged.
    prefixes = tuple(p + "/" for p in swept_prefixes)
    try:
        rows = conn.execute(
            "SELECT id, current_path, missing_since FROM scry__doc"
        ).fetchall() if prefixes else []
    except sqlite3.OperationalError:
        rows = []
    ids_in_file: dict[str, "set[str] | None"] = {}
    for r in rows:
        tick()
        doc_id, cp, missing_since = r[0], r[1], r[2]
        if not cp or not cp.startswith(prefixes):
            continue
        if missing_since is None:
            if cp not in visited and not os.path.exists(os.path.join(root_s, cp)):
                plan.missing.append((doc_id, cp))
        elif cp in visited:
            if cp not in ids_in_file:
                ids_in_file[cp] = _file_doc_ids(root / cp, root)
            ids = ids_in_file[cp]
            if ids is None or doc_id in ids:
                plan.heal.append((doc_id, cp))
    # Rows of files that are gone, anywhere in the index (not only under the
    # swept roots).  Files the walk just saw are known to exist.
    for p in row_paths:
        tick()
        if p not in visited and _file_is_gone(os.path.join(root_s, p)):
            plan.gone_rows.append(p)
    return plan


class SweepApply:
    """The writes of one plan, as steps that each commit on their own."""

    def __init__(self, project_root: Path, plan: SweepPlan) -> None:
        self.root = Path(project_root)
        self.plan = plan
        self.changed = self.flagged_missing = self.healed = self.rows_pruned = 0
        self._body_cfg = get_body_config(self.root)
        self._scopes = get_marker_scopes(self.root)
        self._lf_cfg = get_link_fix_config(self.root)

    def counts(self) -> dict[str, int]:
        return {
            "checked": self.plan.checked,
            "changed": self.changed,
            "flagged_missing": self.flagged_missing,
            "healed": self.healed,
            "rows_pruned": self.rows_pruned,
        }

    def steps(self) -> "Iterator[Callable[[sqlite3.Connection], None]]":
        for items, size, apply in (
            (self.plan.changed, _FILE_STEP, self._index),
            (self.plan.missing, _ROW_STEP, self._flag),
            (self.plan.heal, _FILE_STEP, self._heal),
            (self.plan.gone_rows, _ROW_STEP * 4, self._prune),
        ):
            for start in range(0, len(items), size):
                chunk = items[start : start + size]
                yield lambda conn, apply=apply, chunk=chunk: apply(conn, chunk)

    def _index(self, conn: sqlite3.Connection, chunk: list) -> None:
        from scry.service.surface import reindex_file

        done = 0
        for rel in chunk:
            fp = self.root / rel
            try:
                mtime = fp.stat().st_mtime
            except OSError:
                continue
            try:
                reindex_file(
                    conn,
                    fp,
                    self.root,
                    _commit=False,
                    _body_config=self._body_cfg,
                    _marker_scopes=self._scopes,
                    _link_fix_config=self._lf_cfg,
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
                done = 0
                continue
            done += 1
        conn.commit()
        self.changed += done

    def _flag(self, conn: sqlite3.Connection, chunk: list) -> None:
        now = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for doc_id, cp in chunk:
            if os.path.exists(self.root / cp):
                continue
            # current_path guard: the doc may have moved since the plan.
            self.flagged_missing += conn.execute(
                "UPDATE scry__doc SET missing_since = ? "
                "WHERE id = ? AND current_path = ? AND missing_since IS NULL",
                (now, doc_id, cp),
            ).rowcount
        conn.commit()

    def _heal(self, conn: sqlite3.Connection, chunk: list) -> None:
        from scry.service.surface import _file_doc_ids

        for doc_id, cp in chunk:
            if not os.path.isfile(self.root / cp):
                continue
            ids = _file_doc_ids(self.root / cp, self.root)
            if ids is None or doc_id in ids:
                self.healed += conn.execute(
                    "UPDATE scry__doc SET missing_since = NULL "
                    "WHERE id = ? AND current_path = ? AND missing_since IS NOT NULL",
                    (doc_id, cp),
                ).rowcount
        conn.commit()

    def _prune(self, conn: sqlite3.Connection, chunk: list) -> None:
        from scry.service.surface import prune_gone_file_rows

        self.rows_pruned += prune_gone_file_rows(conn, self.root, chunk)


def sweep(
    conn: sqlite3.Connection,
    project_root: Path,
    roots: Iterable[str],
) -> dict[str, int]:
    """Index changed files under *roots* (paths relative to *project_root*).

    Returns counts: ``checked``, ``changed``, ``flagged_missing``, ``healed``,
    ``rows_pruned``.
    """
    apply = SweepApply(project_root, plan_sweep(conn, project_root, roots))
    for step in apply.steps():
        step(conn)
    return apply.counts()
