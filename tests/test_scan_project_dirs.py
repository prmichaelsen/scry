"""scan_project_dirs / scan_exclude_subdir_names (opt-in scan config)."""
from __future__ import annotations

import os
from pathlib import Path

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


def _paths(conn):
    return {r["id"]: r["current_path"] for r in conn.execute(
        "SELECT id, current_path FROM scry__doc").fetchall()}


def _setup(tmp_path: Path, project_tree: Path) -> Path:
    """Parent project gitignores agent/projects/; one linked repo + one plain dir."""
    (project_tree / ".gitignore").write_text("agent/projects/\n")
    (project_tree / ".scry").mkdir()
    (project_tree / ".scry" / "config.toml").write_text(
        '[watch]\n'
        'exclude_dirs = ["agent/projects"]\n'
        'scan_project_dirs = ["agent/projects"]\n'
        'scan_exclude_subdir_names = ["build", "worktrees"]\n'
    )
    repo = tmp_path.parent / (tmp_path.name + "_linked")
    _w(repo / "src" / "a.py", "# " + _doc("src1").replace("<!--", "").replace("-->", ""))
    _w(repo / "agent" / "design" / "d.md", _doc("des1"))
    _w(repo / "node_modules" / "m" / "x.md", _doc("nm1"))
    _w(repo / "dist" / "x.md", _doc("di1"))
    _w(repo / "build" / "x.md", _doc("bu1"))
    _w(repo / "worktrees" / "w" / "x.md", _doc("wt1"))
    _w(repo / "ignored" / "x.md", _doc("ig1"))
    (repo / ".gitignore").write_text("ignored/\n")
    (project_tree / "agent" / "projects").mkdir(parents=True)
    os.symlink(repo, project_tree / "agent" / "projects" / "linked")
    os.symlink("/nonexistent-dangling-target", project_tree / "agent" / "projects" / "dangling")
    _w(project_tree / "agent" / "projects" / "plain" / "agent" / "p.md", _doc("pl1"))
    return repo


def _expect(paths):
    assert paths["task.des1~12345671"] == "agent/projects/linked/agent/design/d.md"
    assert paths["task.pl1~12345671"] == "agent/projects/plain/agent/p.md"
    for dead in ("nm1", "di1", "bu1", "wt1", "ig1"):
        assert f"task.{dead}~12345671" not in paths, dead


def test_surface_scans_linked_repos_with_apparent_paths(conn, project_tree, tmp_path):
    _setup(tmp_path, project_tree)
    surface(conn, project_root=project_tree)
    paths = _paths(conn)
    _expect(paths)
    assert all(p.startswith("agent/projects/") for p in paths.values())


def test_sweep_scans_linked_repos_through_symlink(conn, project_tree, tmp_path):
    _setup(tmp_path, project_tree)
    out = sweep(conn, project_tree, ["agent/projects"])
    _expect(_paths(conn))
    assert out["changed"] >= 2
    # steady state: nothing changed
    assert sweep(conn, project_tree, ["agent/projects"])["changed"] == 0


def test_sweep_and_surface_agree_no_duplicates(conn, project_tree, tmp_path):
    _setup(tmp_path, project_tree)
    sweep(conn, project_tree, ["agent/projects"])
    surface(conn, project_root=project_tree)
    n = conn.execute("SELECT count(*) FROM scry__doc").fetchone()[0]
    assert n == len(_paths(conn)) == 3  # src py marker + design + plain


def test_stale_missing_flag_is_healed(conn, project_tree, tmp_path):
    _setup(tmp_path, project_tree)
    sweep(conn, project_tree, ["agent/projects"])
    conn.execute("UPDATE scry__doc SET missing_since = '2026-01-01T00:00:00Z'")
    conn.commit()
    out = sweep(conn, project_tree, ["agent/projects"])
    assert out["healed"] == 3
    assert conn.execute("SELECT count(*) FROM scry__doc WHERE missing_since IS NOT NULL").fetchone()[0] == 0
    conn.execute("UPDATE scry__doc SET missing_since = '2026-01-01T00:00:00Z'")
    conn.commit()
    surface(conn, project_root=project_tree)
    assert conn.execute("SELECT count(*) FROM scry__doc WHERE missing_since IS NOT NULL").fetchone()[0] == 0


def test_default_config_unchanged(conn, project_tree):
    """Without the new keys nothing under a gitignored agent/projects is scanned."""
    (project_tree / ".gitignore").write_text("agent/projects/\n")
    _w(project_tree / "agent" / "projects" / "plain" / "agent" / "p.md", _doc("pl2"))
    surface(conn, project_root=project_tree)
    assert _paths(conn) == {}
