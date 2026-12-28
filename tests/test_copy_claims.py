"""An embedded copy of a marker never takes an id from its owning file.

A saved system prompt holds a copy of every file the prompt included, each
with its entry block.  Indexed after the owner, it used to take the owner's
id: the last file indexed won.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scry.service.migration import run_migrations
from scry.service.surface import reindex_file, surface

OWNED = "design.owner~aaaaaaaa"
OTHER = "design.other~bbbbbbbb"


def _entry(doc_id: str, summary: str, body: str = "") -> str:
    return (
        f"<!-- @scry.entry\nid: {doc_id}\nkind: design\nstatus: active\n"
        f"summary: {summary}\n@scry.entry.end -->\n{body}\n"
    )


OWNER_TEXT = _entry(
    OWNED,
    "the owner",
    "<!-- @scry.anchor spot~cccccccc\ndescription: a spot\n@scry.anchor.end -->",
)
# Prose first, then copies of two files, as a saved prompt is laid out.
PROMPT_TEXT = (
    "You are an agent.\n" * 60
    + _entry(OWNED, "a stale copy")
    + _entry(OTHER, "another copy")
)


@pytest.fixture
def project(tmp_path: Path):
    root = tmp_path / "proj"
    (root / ".scry" / "data").mkdir(parents=True)
    (root / "agent" / "runs").mkdir(parents=True)
    conn = sqlite3.connect(str(root / ".scry" / "data" / "project.db"))
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)
    yield root, conn
    conn.close()


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _doc(conn, doc_id: str):
    return conn.execute(
        "SELECT current_path, summary, missing_since FROM scry__doc WHERE id = ?",
        (doc_id,),
    ).fetchone()


def test_saved_prompt_does_not_take_an_id_from_its_owner(project):
    root, conn = project
    owner = _write(root, "agent/design.md", OWNER_TEXT)
    prompt = _write(root, "agent/runs/system-prompt.md", PROMPT_TEXT)

    reindex_file(conn, owner, root)
    reindex_file(conn, prompt, root)

    row = _doc(conn, OWNED)
    assert (row["current_path"], row["summary"]) == ("agent/design.md", "the owner")
    # The id nobody else holds is still found, in the copy.
    assert _doc(conn, OTHER)["current_path"] == "agent/runs/system-prompt.md"
    warned = conn.execute(
        "SELECT file_path FROM scry__warning WHERE kind = 'duplicate_id'"
    ).fetchall()
    assert [w["file_path"] for w in warned] == ["agent/runs/system-prompt.md"]
    # The copy does not remove the owner's anchor.
    anchor = conn.execute(
        "SELECT doc_id FROM scry__anchor WHERE id = 'spot~cccccccc'"
    ).fetchone()
    assert anchor["doc_id"] == OWNED


def test_owner_takes_the_id_back_from_a_saved_prompt(project):
    root, conn = project
    prompt = _write(root, "agent/runs/system-prompt.md", PROMPT_TEXT)
    owner = _write(root, "agent/design.md", OWNER_TEXT)

    reindex_file(conn, prompt, root)
    reindex_file(conn, owner, root)
    reindex_file(conn, prompt, root)

    assert _doc(conn, OWNED)["current_path"] == "agent/design.md"


@pytest.mark.parametrize("prompt_dir", ["agent/a-first", "agent/z-last"])
def test_full_walk_resolves_to_the_owner_in_any_order(project, prompt_dir):
    root, conn = project
    _write(root, "agent/m/design.md", OWNER_TEXT)
    _write(root, f"{prompt_dir}/system-prompt.md", PROMPT_TEXT)

    surface(conn, root, force=True)

    assert _doc(conn, OWNED)["current_path"] == "agent/m/design.md"


def test_copy_keeps_the_id_once_the_owner_is_gone(project):
    root, conn = project
    owner = _write(root, "agent/design.md", OWNER_TEXT)
    prompt = _write(root, "agent/runs/system-prompt.md", PROMPT_TEXT)
    reindex_file(conn, owner, root)
    owner.unlink()

    reindex_file(conn, prompt, root)

    assert _doc(conn, OWNED)["current_path"] == "agent/runs/system-prompt.md"


def test_two_header_claims_still_go_to_the_file_indexed_last(project):
    """A move by copy then delete must follow the new file."""
    root, conn = project
    old = _write(root, "agent/old.md", OWNER_TEXT)
    new = _write(root, "agent/new.md", OWNER_TEXT)

    reindex_file(conn, old, root)
    reindex_file(conn, new, root)

    assert _doc(conn, OWNED)["current_path"] == "agent/new.md"
