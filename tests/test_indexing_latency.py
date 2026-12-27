# @scry.entry
# id: code.scry-indexing-latency-tests~d27e0d22
# kind: code
# status: active
# weight: 0.6
# tags: ["topic:scry", "scry", "topic:latency", "latency", "topic:watcher", "watcher", "topic:tests", "tests"]
# summary: >
#   Tests for how fast the scry watcher indexes a new file: a periodic sweep
#   must not hold up file events, dependency folders get no inotify watch, and
#   a linked project listed by scan_project_dirs is watched live through its
#   link path. Also: sweep blocks writer thread, node_modules watch, symlinked
#   project events, indexing latency, inotify watch count.
# rationale: >
#   Both delays came back silently before: nothing fails when a file is only
#   indexed late.
# applies: changing the sweep, the writer queue, inotify watch registration or symlink watches
# seeded_questions:
#   - "Which tests cover scry indexing latency?"
#   - "sweep blocks watcher events test"
# @scry.entry.end
"""A new file is searchable within a second, during a sweep and in a linked project."""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from scry.service import sweep as sweep_mod
from scry.service.migration import run_migrations
from scry.service.watcher import ScryWatcher

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="inotify watches")


def _doc(name: str) -> str:
    return (
        "<!-- @scry.entry\n"
        f"id: task.{name}~12345678\n"
        "kind: task\nsummary: x\nstatus: active\nweight: 0.5\n"
        "@scry.entry.end -->\n"
    )


def _w(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def _db(tmp_path: Path) -> Path:
    db_path = tmp_path / "scry.db"
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    c.close()
    return db_path


def _project(tmp_path: Path, config: str = "") -> Path:
    project = tmp_path / "proj"
    (project / "docs").mkdir(parents=True)
    (project / ".scry").mkdir()
    (project / ".scry" / "config.toml").write_text(config, encoding="utf-8")
    return project


def _path_of(db_path: Path, name: str) -> "str | None":
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = c.execute(
            "SELECT current_path FROM scry__doc WHERE id = ? AND missing_since IS NULL",
            (f"task.{name}~12345678",),
        ).fetchone()
    finally:
        c.close()
    return row[0] if row else None


def _wait(db_path: Path, name: str, timeout: float = 1.0) -> "str | None":
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _path_of(db_path, name)
        if found:
            return found
        time.sleep(0.02)
    return _path_of(db_path, name)


def _watched(w: ScryWatcher, project: Path) -> set[str]:
    return {os.path.relpath(p, project) for p in w._observer._path_to_wd}


# ----------------------------------------------------------------- change 1


def test_new_file_is_searchable_while_a_sweep_is_walking(tmp_path, monkeypatch):
    project = _project(tmp_path)
    db_path = _db(tmp_path)
    in_sweep, release = threading.Event(), threading.Event()
    real = sweep_mod._load_cache

    def _slow(conn):
        in_sweep.set()
        release.wait(5)
        return real(conn)

    monkeypatch.setattr(sweep_mod, "_load_cache", _slow)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        w._schedule_sweep()
        assert in_sweep.wait(2)
        _w(project / "docs" / "new.md", _doc("during"))
        assert _wait(db_path, "during") == "docs/new.md"
    finally:
        release.set()
        w.stop()


# scan_exclude_dirs falls back to exclude_dirs when unset.
_COLD = '[watch]\nexclude_dirs = ["cold"]\nscan_exclude_dirs = ["none"]\n'


def test_new_file_is_searchable_while_a_sweep_has_a_backlog(tmp_path, monkeypatch):
    """The sweep's own writes give way to file events."""
    project = _project(tmp_path, _COLD)
    for i in range(300):
        _w(project / "cold" / f"f{i:03d}.md", _doc(f"cold{i}"))
    db_path = _db(tmp_path)
    started = threading.Event()
    from scry.service import surface as surface_mod

    real = surface_mod.reindex_file

    def _slow(conn, abs_path, project_root, **kw):
        if "cold" in abs_path.parts:
            started.set()
            time.sleep(0.01)
        return real(conn, abs_path, project_root, **kw)

    monkeypatch.setattr(surface_mod, "reindex_file", _slow)
    monkeypatch.setattr("scry.service.watcher.reindex_file", _slow)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        w._schedule_sweep()
        assert started.wait(2)
        _w(project / "docs" / "new.md", _doc("backlog"))
        assert _wait(db_path, "backlog") == "docs/new.md"
        assert _path_of(db_path, "cold299") is None, "the sweep should still be running"
        w.flush()
        assert _path_of(db_path, "cold299") == "cold/f299.md"
    finally:
        w.stop()


def test_flush_waits_for_the_whole_sweep(tmp_path):
    project = _project(tmp_path, _COLD)
    for i in range(40):
        _w(project / "cold" / f"f{i:02d}.md", _doc(f"cold{i}"))
    db_path = _db(tmp_path)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        w._schedule_sweep()
        w.flush()
        assert all(_path_of(db_path, f"cold{i}") for i in range(40))
    finally:
        w.stop()


def test_every_sweep_runs_on_the_same_thread(tmp_path, monkeypatch):
    """A new thread per sweep grew the daemon's memory with each one."""
    project = _project(tmp_path)
    used: list[int] = []
    real = sweep_mod._load_cache

    def _record(conn):
        used.append(threading.get_ident())
        return real(conn)

    monkeypatch.setattr(sweep_mod, "_load_cache", _record)
    w = ScryWatcher(project_root=project, db_path=_db(tmp_path), periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        for _ in range(3):
            w._last_sweep_time = w._last_rescan_time = -1e9
            w._schedule_sweep()
            w.flush()
        assert len(used) == 3 and len(set(used)) == 1
    finally:
        w.stop()


# ----------------------------------------------------------------- change 2

_LINKED_CONFIG = (
    "[watch]\n"
    'scan_project_dirs = ["agent/projects"]\n'
    'scan_exclude_subdir_names = ["build"]\n'
)


def _linked(tmp_path: Path, config: str = _LINKED_CONFIG) -> tuple[Path, Path]:
    project = _project(tmp_path, config)
    (project / ".gitignore").write_text("agent/projects/\n", encoding="utf-8")
    repo = tmp_path / "linked-repo"
    for d in ("src", "node_modules/m", "dist", "build", "ignored", ".git"):
        (repo / d).mkdir(parents=True)
    (repo / ".gitignore").write_text("ignored/\nsrc/skip.md\n", encoding="utf-8")
    (project / "agent" / "projects").mkdir(parents=True)
    os.symlink(repo, project / "agent" / "projects" / "linked")
    return project, repo


@linux_only
def test_dependency_and_build_folders_get_no_watch(tmp_path):
    project, repo = _linked(tmp_path)
    (project / "web" / "node_modules" / "m").mkdir(parents=True)
    (project / "web" / "build").mkdir()
    (project / "node_modules" / "m").mkdir(parents=True)
    (project / "build").mkdir()
    w = ScryWatcher(project_root=project, db_path=_db(tmp_path), periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        (repo / "src" / "node_modules" / "late").mkdir(parents=True)
        (project / "web" / "lib" / "node_modules").mkdir(parents=True)
        time.sleep(0.5)
        watched = _watched(w, project)
        assert "agent/projects/linked/src" in watched
        assert "web/lib" in watched
        bad = [
            p for p in watched
            if {"node_modules", "dist", "build", "ignored"} & set(p.split(os.sep))
        ]
        assert bad == []
        assert not [p for p in watched if p.startswith("..")], "watched by target path"
    finally:
        w.stop()


@linux_only
def test_new_file_in_a_linked_project_is_searchable(tmp_path):
    project, repo = _linked(tmp_path)
    db_path = _db(tmp_path)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        _w(repo / "src" / "a.md", _doc("linked"))
        _w(repo / "src" / "deep" / "er" / "b.md", _doc("deep"))
        _w(repo / "top.md", _doc("top"))
        assert _wait(db_path, "linked") == "agent/projects/linked/src/a.md"
        assert _wait(db_path, "deep") == "agent/projects/linked/src/deep/er/b.md"
        assert _wait(db_path, "top") == "agent/projects/linked/top.md"
    finally:
        w.stop()


@linux_only
def test_linked_project_ignore_rules_apply_to_events(tmp_path):
    """A file the sweep would skip is not indexed by the watcher either."""
    project, repo = _linked(tmp_path)
    db_path = _db(tmp_path)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        _w(repo / "src" / "skip.md", _doc("skipped"))
        _w(repo / "src" / "kept.md", _doc("kept"))
        assert _wait(db_path, "kept")
        time.sleep(0.4)
        w.flush()
        assert _path_of(db_path, "skipped") is None
    finally:
        w.stop()


@linux_only
def test_project_linked_after_startup_is_watched(tmp_path):
    project, _repo = _linked(tmp_path)
    db_path = _db(tmp_path)
    other = tmp_path / "other-repo"
    (other / "src").mkdir(parents=True)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        os.symlink(other, project / "agent" / "projects" / "other")
        time.sleep(0.5)
        _w(other / "src" / "late.md", _doc("latelink"))
        assert _wait(db_path, "latelink") == "agent/projects/other/src/late.md"
    finally:
        w.stop()


@linux_only
def test_a_link_back_into_the_project_keeps_the_real_path(tmp_path):
    """One folder, one watch: events are reported under the folder's own path."""
    project, _repo = _linked(tmp_path)
    (project / "docs" / "sub").mkdir()
    os.symlink(project / "docs", project / "agent" / "projects" / "inside")
    db_path = _db(tmp_path)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        _w(project / "docs" / "sub" / "r.md", _doc("real"))
        assert _wait(db_path, "real") == "docs/sub/r.md"
    finally:
        w.stop()


@linux_only
def test_respect_ignore_files_in_is_opt_in_per_folder(tmp_path):
    project = _project(tmp_path, '[watch]\nrespect_ignore_files_in = ["tracks"]\n')
    (project / ".gitignore").write_text("output/\n*.tmp.md\n")
    for d in ("tracks/t/output", "drafts/output"):
        (project / d).mkdir(parents=True)
    db_path = _db(tmp_path)
    w = ScryWatcher(project_root=project, db_path=db_path, periodic_rescan_s=0)
    try:
        w.start(run_cold_scan=False)
        _w(project / "tracks" / "t" / "output" / "o.md", _doc("outdir"))
        _w(project / "tracks" / "t" / "a.tmp.md", _doc("tmpfile"))
        _w(project / "drafts" / "output" / "d.md", _doc("elsewhere"))
        _w(project / "tracks" / "t" / "kept.md", _doc("kept"))
        assert _wait(db_path, "kept")
        assert _wait(db_path, "elsewhere") == "drafts/output/d.md"
        time.sleep(0.4)
        w.flush()
        assert _path_of(db_path, "outdir") is None
        assert _path_of(db_path, "tmpfile") is None
        watched = _watched(w, project)
        assert "tracks/t/output" not in watched
        assert "drafts/output" in watched
    finally:
        w.stop()
