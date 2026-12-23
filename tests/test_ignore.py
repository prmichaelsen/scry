"""The shared ignore matcher must agree with git."""
import random
import shutil
import subprocess

import pytest

from scry.service.ignore import IgnoreRules
from scry.service.surface import _walk_project

FILES = [
    "keep.md", "a.log", "foo/keep.md", "foo/x.md", "foo/sub/keep.md",
    "a/b/x.md", "a/b/x.txt", "a/foo/bar/x.md", "out/x.md", "out.txt",
    "b/a.log", "b/foo", "a b/x.md", "a-b/[x].md",
]
PATTERNS = [
    "*", "!*/", "!*.md", "*.log", "!a.log", "foo", "foo/", "!foo/", "foo/*",
    "foo/**", "!foo/keep.md", "/foo", "**/foo", "a/**/x.md", "a/*", "!a/b",
    "!a/b/", "out*", "!out*/", "/out", "b/foo/", "[ab]", "[!a]", "[a-c]*",
    "[[:alpha:]]", "?", "a\\ b", "\\!x", "#c", "", "x.md  ", "**", "/*",
    "!/a", "***.md", "a**", "sub/", "[", "*\\[x\\].md", "**/", "!**/b/**",
]


def make_tree(root, rules):
    for f in FILES:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text("x")
    for name, lines in rules.items():
        (root / name).write_text("\n".join(lines) + "\n")


def git_ignored(root):
    out = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--no-index",
         "--stdin", "-z"],
        cwd=root, input="\0".join(FILES) + "\0", capture_output=True, text=True,
    )
    assert out.returncode in (0, 1), out.stderr
    return {p for p in out.stdout.split("\0") if p}


CASES = [
    {".gitignore": ["*", "!*/", "!*.md"]},
    {".gitignore": ["foo/**", "!foo/keep.md"]},
    {".gitignore": ["foo/", "!foo/keep.md"]},
    {".gitignore": ["foo/*", "!foo/keep.md"]},
    {".gitignore": ["out*", "!out*/"]},
    {".gitignore": ["*.md"], "a/.gitignore": ["!x.md"]},
]
_rng = random.Random(7)
CASES += [
    {
        ".gitignore": _rng.choices(PATTERNS, k=_rng.randint(1, 5)),
        "a/.gitignore": _rng.choices(PATTERNS, k=_rng.randint(0, 2)),
    }
    for _ in range(60)
]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_matches_git(tmp_path):
    for i, rules in enumerate(CASES):
        root = tmp_path / str(i)
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        make_tree(root, rules)
        matcher = IgnoreRules(root)
        ours = {f for f in FILES if matcher.ignored(f)}
        assert ours == git_ignored(root), rules
        walked = {p.relative_to(root).as_posix() for p in _walk_project(root)}
        assert walked & set(FILES) == set(FILES) - ours, rules


def test_edits_are_seen_and_scryignore_is_separate(tmp_path):
    rules = tmp_path / ".gitignore"
    rules.write_text("a.md\n")
    assert IgnoreRules(tmp_path).ignored("a.md")
    rules.write_text("b.md\n")
    assert not IgnoreRules(tmp_path).ignored("a.md")
    (tmp_path / ".scryignore").write_text("!b.md\nc.md\n")
    matcher = IgnoreRules(tmp_path)
    assert matcher.ignored("b.md") and matcher.ignored("c.md")


def test_symlinked_project_uses_its_own_rules(tmp_path):
    outside = tmp_path / "ext"
    (outside / "skip").mkdir(parents=True)
    (outside / "skip/x.md").write_text("x")
    (outside / "doc.md").write_text("x")
    (outside / ".gitignore").write_text("skip/\n")
    root = tmp_path / "root"
    (root / "projects").mkdir(parents=True)
    (root / ".gitignore").write_text("*.md\nlink\n")
    (root / "projects/link").symlink_to(outside)
    walked = {p.relative_to(root).as_posix() for p in _walk_project(root)}
    assert "projects/link/doc.md" in walked
    assert "projects/link/skip/x.md" not in walked


def test_gitignored_track_tree_is_scanned_and_swept(conn, project_tree):
    from scry.config import get_scry_dir
    from scry.service.surface import surface
    from scry.service.sweep import sweep
    from scry.service.watcher import ScryWatcher, _Handler

    root = project_tree
    scry_dir = get_scry_dir(root)
    scry_dir.mkdir(parents=True, exist_ok=True)
    (scry_dir / "config.toml").write_text(
        '[watch]\nwatch_track_tree_dirs = ["agent/runtime/tracks"]\n'
        "scan_exclude_dirs = []\n"
    )
    (root / ".gitignore").write_text("agent/runtime/\n*.log\n")
    tracks = root / "agent/runtime/tracks"
    (tracks / "main/reports").mkdir(parents=True)
    (tracks / ".gitignore").write_text("skip.md\n")

    def doc(path, name):
        path.write_text(
            f"<!-- @scry.entry\nid: design.{name}\nkind: design\nsummary: s\n"
            "status: active\nweight: 0.5\n@scry.entry.end -->\n"
        )

    doc(tracks / "main/wake.md", "wake~aaaaaaaa")
    doc(tracks / "main/skip.md", "skip~bbbbbbbb")
    doc(root / "agent/runtime/other.md", "other~cccccccc")

    def live():
        return {
            r[0] for r in conn.execute(
                "SELECT current_path FROM scry__doc WHERE missing_since IS NULL"
            )
        }

    wake = "agent/runtime/tracks/main/wake.md"
    report = "agent/runtime/tracks/main/reports/r.md"
    surface(conn, project_root=root)
    assert live() == {wake}
    doc(root / report, "report~dddddddd")
    sweep(conn, root, ["agent"])
    assert live() == {wake, report}
    surface(conn, project_root=root)
    assert live() == {wake, report}
    surface(conn, project_root=root, path="agent/runtime")
    assert {wake, report} <= live()

    handler = _Handler(ScryWatcher(root, root / "project.db"))
    assert not handler._excluded(str(root / wake))
    assert handler._excluded(str(tracks / "main/skip.md"))
    assert handler._excluded(str(root / "agent/runtime/other.md"))
