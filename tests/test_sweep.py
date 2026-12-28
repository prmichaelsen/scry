"""Periodic stat-sweep tests (v0.52.4)."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from scry.service.surface import surface
from scry.service.sweep import sweep


def _doc(i: str, summary: str = "x") -> str:
    return (
        "<!-- @scry.entry\n"
        f"id: task.{i}~1234567{i[-1] if i[-1].isdigit() else '0'}\n"
        "kind: task\n"
        f"summary: {summary}\n"
        "status: active\nweight: 0.5\n"
        "@scry.entry.end -->\n"
    )


def _w(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def _ids(conn):
    return {r["id"] for r in conn.execute("SELECT id FROM scry__doc").fetchall()}


def test_sweep_indexes_new_and_changed_file(conn, project_tree):
    _w(project_tree / "tr" / "t1" / "a.md", _doc("a1"))
    out = sweep(conn, project_tree, ["tr"])
    assert out["changed"] == 1
    assert "task.a1~12345671" in _ids(conn)
    # unchanged -> skipped
    assert sweep(conn, project_tree, ["tr"])["changed"] == 0
    # modified -> reindexed
    p = project_tree / "tr" / "t1" / "a.md"
    _w(p, _doc("a1", "changed"))
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert sweep(conn, project_tree, ["tr"])["changed"] == 1
    row = conn.execute("SELECT summary FROM scry__doc WHERE id='task.a1~12345671'").fetchone()
    assert row["summary"] == "changed"


def test_sweep_shares_mtime_cache_with_surface(conn, project_tree):
    _w(project_tree / "tr" / "t1" / "a.md", _doc("a2"))
    surface(conn, project_root=project_tree)
    out = sweep(conn, project_tree, ["tr"])
    assert out["checked"] >= 1
    assert out["changed"] == 0  # surface already stored the float mtime


def test_sweep_prunes_dot_dirs_and_exclude_filenames(conn, project_tree):
    _w(project_tree / "tr" / "t1" / ".instances" / "1" / "f.md", _doc("a3"))
    _w(project_tree / "tr" / "t1" / ".consumed" / "g.md", _doc("a4"))
    (project_tree / ".scry").mkdir()
    (project_tree / ".scry" / "config.toml").write_text(
        '[watch]\nexclude_filenames = ["skipme.md"]\n'
    )
    _w(project_tree / "tr" / "t1" / "skipme.md", _doc("a5"))
    out = sweep(conn, project_tree, ["tr"])
    assert out["changed"] == 0
    assert _ids(conn) == set()


def test_sweep_honours_scan_exclude_and_gitignore(conn, project_tree):
    (project_tree / ".scry").mkdir()
    (project_tree / ".scry" / "config.toml").write_text(
        '[watch]\nscan_exclude_dirs = ["tr/skip"]\n'
    )
    _w(project_tree / "tr" / "skip" / "a.md", _doc("a6"))
    _w(project_tree / "tr" / "t1" / "ign.md", _doc("a7"))
    _w(project_tree / "tr" / "t1" / "ok.md", _doc("a8"))
    (project_tree / "tr" / ".gitignore").write_text("ign.md\n")
    sweep(conn, project_tree, ["tr"])
    assert _ids(conn) == {"task.a8~12345678"}


def test_sweep_flags_deleted_doc_missing(conn, project_tree):
    p = project_tree / "tr" / "t1" / "a.md"
    _w(p, _doc("a9"))
    sweep(conn, project_tree, ["tr"])
    p.unlink()
    out = sweep(conn, project_tree, ["tr"])
    assert out["flagged_missing"] == 1
    row = conn.execute("SELECT missing_since FROM scry__doc").fetchone()
    assert row["missing_since"] is not None


def test_sweep_ignores_missing_root_and_dir_symlinks(conn, project_tree):
    assert sweep(conn, project_tree, ["nope"])["checked"] == 0
    real = project_tree / "elsewhere"
    _w(real / "x.md", _doc("a1"))
    (project_tree / "tr").mkdir()
    os.symlink(real, project_tree / "tr" / "link")
    assert sweep(conn, project_tree, ["tr"])["checked"] == 0


def test_periodic_callback_enqueues_sweep_and_indexes_uncovered_path(tmp_path: Path):
    """With track_tree_dirs set, the periodic timer runs sweep(), not surface()."""
    import sqlite3

    from scry.service.migration import run_migrations
    from scry.service.watcher import ScryWatcher

    project = tmp_path / "proj"
    (project / "agent" / "runtime" / "tracks" / "t1" / "output").mkdir(parents=True)
    db_path = tmp_path / "scry.db"
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    c.close()
    w = ScryWatcher(
        project_root=project,
        db_path=db_path,
        track_tree_dirs=frozenset({"agent/runtime/tracks"}),
        periodic_rescan_s=0,  # callback invoked by hand; no timer re-arm
    )
    try:
        w.start(run_cold_scan=False)
        # output/ has no inotify watch (only root, reports/, inbox/ do).
        _w(project / "agent/runtime/tracks/t1/output/n.md", _doc("b1"))
        w._periodic_rescan_callback()
        w.flush()
        c = sqlite3.connect(str(db_path))
        got = [r[0] for r in c.execute("SELECT id FROM scry__doc")]
        c.close()
        assert "task.b1~12345671" in got
    finally:
        w.stop()


def test_reindex_skips_oversize_file(conn, project_tree, monkeypatch):
    """A file above MAX_INDEXABLE_FILE_BYTES is not read or parsed."""
    from scry.service import surface as surface_mod

    monkeypatch.setattr(surface_mod, "MAX_INDEXABLE_FILE_BYTES", 150)
    big = project_tree / "agent" / "big.md"
    _w(big, _doc("c1") + "x" * 400)
    small = project_tree / "agent" / "small.md"
    _w(small, _doc("c2"))
    assert surface_mod.reindex_file(conn, big, project_tree).docs == []
    assert len(surface_mod.reindex_file(conn, small, project_tree).docs) == 1
    assert _ids(conn) == {"task.c2~12345672"}


def test_pacer_rests_in_proportion_to_cpu_used():
    from scry.service.sweep import _PACE_EVERY, Pacer

    cpu = [0.0]
    rests: list[float] = []
    pacer = Pacer(0.2, wait=rests.append, clock=lambda: cpu[0])
    for _ in range(_PACE_EVERY * 3):
        cpu[0] += 0.1 / _PACE_EVERY  # 0.1 s of CPU per batch of items
        pacer.tick()
    # 20 % of a core: 0.4 s of rest for each 0.1 s of work.
    assert rests == pytest.approx([0.4, 0.4, 0.4])


def test_pacer_does_not_rest_after_little_cpu():
    from scry.service.sweep import _PACE_EVERY, Pacer

    rests: list[float] = []
    pacer = Pacer(0.2, wait=rests.append, clock=lambda: 0.0)
    for _ in range(_PACE_EVERY * 4):
        pacer.tick()
    assert rests == []
