"""A scry__file row exists only for a file the index can read now.

The watcher's delete, the periodic sweep and an unforced walk must all leave
the same result for a deleted file: no row, no full-text entry, and its doc
kept with ``missing_since`` set.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from scry.service.migration import run_migrations
from scry.service.surface import handle_file_deletion, surface
from scry.service.sweep import sweep

ENTRY = """\
<!-- @scry.entry
id: task.example~12345678
kind: task
summary: example
status: active
weight: 0.5
@scry.entry.end -->
zebracorn prose.
"""
REL = "notes/doc.md"


def _project(root: Path, config: str = "") -> Path:
    (root / ".scry").mkdir(parents=True)
    (root / ".scry" / "config.toml").write_text(config, encoding="utf-8")
    return root


def _write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _conn(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    return c


def _row(conn: sqlite3.Connection, rel: str) -> "tuple | None":
    r = conn.execute("SELECT path FROM scry__file WHERE path = ?", (rel,)).fetchone()
    return None if r is None else tuple(r)


def _hits(conn: sqlite3.Connection, word: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM scry__file_fts WHERE scry__file_fts MATCH ?", (word,)
    ).fetchone()[0]


def _notice(path_name: str, conn: sqlite3.Connection, root: Path) -> None:
    if path_name == "watcher":
        handle_file_deletion(conn, REL)
    elif path_name == "sweep":
        sweep(conn, root, ["notes"])
    else:
        surface(conn, project_root=root)


def _indexed_then_deleted(tmp_path: Path) -> "tuple[Path, sqlite3.Connection]":
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    f = _write(root / REL, ENTRY)
    surface(conn, project_root=root)
    assert _row(conn, REL) and _hits(conn, "zebracorn") == 1
    f.unlink()
    return root, conn


@pytest.mark.parametrize("path_name", ["watcher", "sweep", "surface"])
def test_deleted_file_has_no_row_and_doc_is_kept(tmp_path: Path, path_name: str) -> None:
    root, conn = _indexed_then_deleted(tmp_path)
    _notice(path_name, conn, root)

    assert _row(conn, REL) is None
    assert _hits(conn, "zebracorn") == 0
    doc = conn.execute(
        "SELECT missing_since FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert doc is not None and doc[0]


def test_sweep_removes_rows_outside_the_swept_roots(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    top = _write(root / "top.txt", "quokka\n")
    keep = _write(root / "other.txt", "wombat\n")
    surface(conn, project_root=root)
    top.unlink()

    assert sweep(conn, root, ["notes"])["rows_pruned"] == 1
    assert _row(conn, "top.txt") is None
    assert _row(conn, keep.name) is not None


@pytest.mark.parametrize("path_name", ["sweep", "surface"])
def test_dangling_project_link_loses_rows_until_target_returns(
    tmp_path: Path, path_name: str
) -> None:
    root = _project(tmp_path / "p", '[watch]\nscan_project_dirs = ["projects"]\n')
    conn = _conn(tmp_path / "db")
    drive = tmp_path / "drive" / "app"
    _write(drive / "a.txt", "axolotl\n")
    (root / "projects").mkdir()
    (root / "projects" / "app").symlink_to(drive)
    surface(conn, project_root=root)
    assert _hits(conn, "axolotl") == 1

    drive.rename(tmp_path / "drive" / "unmounted")
    _notice(path_name, conn, root)
    assert _row(conn, "projects/app/a.txt") is None

    (tmp_path / "drive" / "unmounted").rename(drive)
    sweep(conn, root, ["projects"]) if path_name == "sweep" else surface(
        conn, project_root=root
    )
    assert _hits(conn, "axolotl") == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("mode", [0o000, 0o111])
def test_directory_that_cannot_be_listed_keeps_its_rows(
    tmp_path: Path, mode: int, force: bool
) -> None:
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    _write(root / "locked/a.txt", "narwhal\n")
    surface(conn, project_root=root)

    (root / "locked").chmod(mode)
    try:
        sweep(conn, root, ["locked"])
        surface(conn, project_root=root, force=force)
        assert _row(conn, "locked/a.txt") is not None
    finally:
        (root / "locked").chmod(0o755)


def test_large_backlog_is_removed_in_batches(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    for i in range(450):
        _write(root / f"many/{i}.txt", f"pangolin {i}\n")
    surface(conn, project_root=root)
    shutil.rmtree(root / "many")

    assert sweep(conn, root, ["many"])["rows_pruned"] == 450
    assert _hits(conn, "pangolin") == 0
