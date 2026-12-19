"""A marked file written into a directory created after startup is indexed.

Regression for the reflection report of 2026-12-19: ``docs/setup/gemini-live.md``
(``docs/setup/`` new in the commit) had no index row two hours later.
The inotify observer adds the watch for a new directory only after it reads
the directory's create event, so a file written in between (git checkout,
``mkdir -p`` then write) produced no event, and nothing walked the directory.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from scry.service.migration import run_migrations
from scry.service.watcher import ScryWatcher


def _marker(doc_id: str) -> str:
    return (
        "<!-- @scry.entry\n"
        f"id: {doc_id}\nkind: pattern\nsummary: new subdir test\n"
        "status: active\nweight: 0.1\n@scry.entry.end -->\n"
    )


def _project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    (project / "docs").mkdir(parents=True)
    (project / "agent" / "runtime" / "tracks").mkdir(parents=True)
    db_path = project / ".scry" / "data" / "project.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)
    conn.close()
    return project, db_path


def _has(db_path: Path, doc_id: str) -> bool:
    c = sqlite3.connect(str(db_path))
    try:
        return c.execute("SELECT 1 FROM scry__doc WHERE id=?", (doc_id,)).fetchone() is not None
    finally:
        c.close()


def _wait_for(db_path: Path, doc_id: str, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _has(db_path, doc_id):
            return True
        time.sleep(0.1)
    return False


def _run(tmp_path: Path, exclude: frozenset, nested: bool) -> None:
    project, db_path = _project(tmp_path)
    w = ScryWatcher(
        project_root=project, db_path=db_path, debounce_ms=20,
        exclude_dirs=exclude, periodic_rescan_s=0,
    )
    try:
        w.start(run_cold_scan=False)
        time.sleep(0.3)
        # Directory and file land back to back, as a git checkout does.
        target = project / "docs" / "setup" / ("deeper" if nested else "")
        target.mkdir(parents=True)
        (target / "gemini-live.md").write_text(_marker("pattern.new-subdir~aaaa0001"), encoding="utf-8")
        assert _wait_for(db_path, "pattern.new-subdir~aaaa0001"), (
            "marked file in a directory created after startup was not indexed"
        )
    finally:
        w.stop()


def test_new_subdir_marked_file_indexed_new_subdir(tmp_path: Path) -> None:
    _run(tmp_path, frozenset(), nested=False)


def test_new_subdir_marked_file_indexed_with_exclude_dirs(tmp_path: Path) -> None:
    _run(tmp_path, frozenset({"agent/runtime/tracks"}), nested=False)


def test_new_subdir_nested_directory_creation(tmp_path: Path) -> None:
    _run(tmp_path, frozenset(), nested=True)


def test_new_subdir_file_written_before_watch_is_added(tmp_path: Path) -> None:
    """Deterministic version of the race: the file exists before the new
    directory's watch does, so inotify never reports it."""
    project, db_path = _project(tmp_path)
    w = ScryWatcher(
        project_root=project, db_path=db_path, debounce_ms=20,
        exclude_dirs=frozenset(), periodic_rescan_s=0,
    )
    try:
        w.start(run_cold_scan=False)
        time.sleep(0.3)
        obs = w._observer
        orig = obs._add_new_subdir_watch

        def delayed(dir_path, handler, iwatch):
            # Files appear after the create event is read, before the watch.
            if dir_path.endswith("racy"):
                (Path(dir_path) / "late.md").write_text(
                    _marker("pattern.new-subdir-race~aaaa0002"), encoding="utf-8")
            return orig(dir_path, handler, iwatch)

        obs._add_new_subdir_watch = delayed
        (project / "docs" / "racy").mkdir()
        assert _wait_for(db_path, "pattern.new-subdir-race~aaaa0002")
    finally:
        w.stop()


def test_periodic_sweep_roots_include_watched_dirs(tmp_path: Path) -> None:
    """A file whose event was lost is found by the periodic sweep: its roots
    cover watched top-level directories, not only the excluded paths."""
    project, db_path = _project(tmp_path)
    (project / ".hidden").mkdir()
    w = ScryWatcher(
        project_root=project, db_path=db_path,
        exclude_dirs=frozenset({"agent/runtime/tracks"}), periodic_rescan_s=0,
    )
    roots = w._sweep_roots()
    assert {"docs", "agent", "agent/runtime/tracks"} <= roots
    assert ".hidden" not in roots


def test_sweep_indexes_marked_file_in_watched_dir(tmp_path: Path) -> None:
    from scry.service.sweep import sweep

    project, db_path = _project(tmp_path)
    (project / "docs" / "setup").mkdir()
    (project / "docs" / "setup" / "x.md").write_text(
        _marker("pattern.new-subdir-sweep~aaaa0003"), encoding="utf-8")
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        # "agent/runtime/tracks" is nested under "agent": walked once.
        res = sweep(conn, project, {"docs", "agent", "agent/runtime/tracks"})
    finally:
        conn.close()
    assert res["changed"] == 1
    assert _has(db_path, "pattern.new-subdir-sweep~aaaa0003")
