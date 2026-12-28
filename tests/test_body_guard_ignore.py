"""The stored-body check agrees with the scan about what is ignored."""
from __future__ import annotations

from pathlib import Path

import pytest

from scry.service.body_guard import is_ignored, purge_forbidden_bodies
from scry.service.surface import _walk_project, reindex_file


def _write(root: Path, rel: str, text: str = "words\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _body(conn, rel: str) -> str:
    row = conn.execute("SELECT body FROM scry__file WHERE path = ?", (rel,)).fetchone()
    return row[0] if row else ""


@pytest.mark.parametrize(
    "rules, rel, stored",
    [
        ("*\n!*/\n!*.md\n", "sub/deep/a.md", True),
        ("*\n!*/\n!*.md\n", "sub/deep/a.txt", False),
        ("foo/*\n!foo/keep.md\n", "foo/keep.md", True),
        ("foo/\n!foo/keep.md\n", "foo/keep.md", False),
    ],
)
def test_body_follows_git_rules(project_tree: Path, conn, rules, rel, stored) -> None:
    _write(project_tree, ".gitignore", rules)
    reindex_file(conn, _write(project_tree, rel), project_tree)
    assert bool(_body(conn, rel)) is stored
    purge_forbidden_bodies(conn, project_tree)
    assert bool(_body(conn, rel)) is stored


def test_ignored_track_tree_keeps_bodies_except_its_own_rules(
    project_tree: Path, conn
) -> None:
    _write(project_tree, ".gitignore", "agent/runtime/\n")
    _write(
        project_tree, ".scry/config.toml",
        '[watch]\nwatch_track_tree_dirs = ["agent/runtime/tracks"]\n',
    )
    _write(project_tree, "agent/runtime/tracks/.gitignore", "private.md\n")
    base = "agent/runtime/tracks/t1/"
    for name in ("wake.md", "private.md"):
        reindex_file(conn, _write(project_tree, base + name), project_tree)
    reindex_file(conn, _write(project_tree, "agent/runtime/x.md"), project_tree)
    assert _body(conn, base + "wake.md")
    assert not _body(conn, base + "private.md")
    assert not _body(conn, "agent/runtime/x.md")
    assert purge_forbidden_bodies(conn, project_tree) == (0, 0)


def test_linked_directories_match_the_walk(project_tree: Path, tmp_path_factory) -> None:
    outside = tmp_path_factory.mktemp("outside")
    _write(outside, ".gitignore", "no.md\n")
    _write(project_tree, ".gitignore", "out\nreal/no.md\n")
    for d in (outside, project_tree / "real"):
        for name in ("yes.md", "no.md"):
            _write(d, name)
    (project_tree / "out").symlink_to(outside)
    walked = {str(p.relative_to(project_tree)) for p in _walk_project(project_tree)}
    assert "out/yes.md" in walked and "out/no.md" not in walked
    for rel in ("out/yes.md", "out/no.md", "real/yes.md", "real/no.md"):
        assert is_ignored(rel, project_tree, frozenset()) is (rel not in walked), rel
    # A second name for a directory inside the tree gets the target's rules.
    (project_tree / "alias").symlink_to(project_tree / "real")
    assert is_ignored("alias/no.md", project_tree, frozenset())
    assert not is_ignored("alias/yes.md", project_tree, frozenset())
