"""Secret and ignored files never get a stored body (all values are made up)."""

from __future__ import annotations

from pathlib import Path

import pytest

from scry.service.body_guard import erase_free_space, is_secret_path, purge_forbidden_bodies
from scry.service.surface import reindex_file

MARKER = "zz-made-up-value-7Qm2xK9vLp"


def _write(root: Path, rel: str, text: str = MARKER) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text + "\n", encoding="utf-8")
    return p


def _body(conn, rel: str) -> str:
    row = conn.execute("SELECT body FROM scry__file WHERE path = ?", (rel,)).fetchone()
    return row[0] if row else ""


@pytest.mark.parametrize(
    "rel",
    [
        "conf/secrets/probe.api_key",  # secret by path, no ignore file at all
        "conf/secrets/nested/probe",
        ".env",
        "app/.env.production",
        "app/.dev.vars",
        "agent/state/voice.bak",  # gitignored below
        "agent/private/note.txt",  # scryignored below
    ],
)
def test_watcher_path_stores_no_body(project_tree: Path, conn, rel: str) -> None:
    _write(project_tree, ".gitignore", "agent/state/")
    _write(project_tree, ".scryignore", "agent/private/")
    fp = _write(project_tree, rel)
    reindex_file(conn, fp, project_tree)  # the call the watcher makes
    assert _body(conn, rel) == ""
    hits = conn.execute(
        "SELECT COUNT(*) FROM scry__file_fts WHERE scry__file_fts MATCH ?", (f'"{MARKER}"',)
    ).fetchone()[0]
    assert hits == 0


def test_ordinary_files_and_templates_keep_their_body(project_tree: Path, conn) -> None:
    for rel in ("agent/design/a.md", ".env.example"):
        reindex_file(conn, _write(project_tree, rel), project_tree)
        assert MARKER in _body(conn, rel)
    assert not is_secret_path("agent/lib/secrets.py")


def test_linked_project_follows_its_own_ignore_files(project_tree: Path, conn) -> None:
    _write(project_tree, ".gitignore", "agent/projects/")
    _write(project_tree, "agent/projects/x/.gitignore", "out.txt")
    (project_tree / ".scry").mkdir(exist_ok=True)
    (project_tree / ".scry" / "config.toml").write_text(
        '[watch]\nscan_project_dirs = ["agent/projects"]\n', encoding="utf-8"
    )
    for rel in ("agent/projects/x/kept.md", "agent/projects/x/out.txt"):
        reindex_file(conn, _write(project_tree, rel), project_tree)
    assert MARKER in _body(conn, "agent/projects/x/kept.md")
    assert _body(conn, "agent/projects/x/out.txt") == ""


def test_purge_removes_stored_text_from_the_file(project_tree: Path, conn) -> None:
    rel = "conf/secrets/old.key"
    _write(project_tree, rel)
    conn.execute(
        "INSERT INTO scry__file(path, body, content_hash, last_modified) VALUES (?,?,'h','1')",
        (rel, MARKER),
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    assert MARKER.encode() in db.read_bytes()
    assert purge_forbidden_bodies(conn, project_tree) == (1, 0)
    assert erase_free_space(conn)
    conn.close()
    for f in db.parent.glob("project.db*"):
        assert MARKER.encode() not in f.read_bytes(), f.name
