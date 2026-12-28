# @scry.entry
# id: code.scry-prune-docs-test~d4c4a5bb
# kind: code
# status: active
# weight: 0.4
# tags: ["topic:scry", "scry", "topic:prune", "prune", "topic:testing", "testing"]
# summary: >
#   Scratch-database tests of `scry prune-docs`: which rows go, which stay,
#   their join and full-text rows, and that a dry run changes nothing.
#   Also: prune-docs test, file-less doc rows.
# rationale: >
#   The command deletes rows that no walk of the tree can bring back.
# applies: changing prune-docs, checking what it deletes
# seeded_questions:
#   - "What does the scry prune-docs test cover?"
# @scry.entry.end
"""``scry prune-docs`` deletes listed rows with no file, and nothing else."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scry import cli
from scry.service import prune
from scry.service.migration import run_migrations

GONE = ["task.gone-1~aaaaaaaa", "deliverable.gone-2~bbbbbbbb"]
HAS_FILE = "task.has-file~cccccccc"
UNLISTED = "task.unlisted~dddddddd"
ALL = [*GONE, HAS_FILE, UNLISTED]


def _add(conn: sqlite3.Connection, doc_id: str, path: str | None) -> None:
    conn.execute(
        "INSERT INTO scry__doc(id, kind, summary, current_path) VALUES (?, 'task', ?, ?)",
        (doc_id, "zebracorn", path),
    )
    conn.execute("INSERT INTO scry__doc_tag(doc_id, tag) VALUES (?, 'quokka')", (doc_id,))
    conn.execute("INSERT INTO scry__doc_tag_fts(tag, doc_id) VALUES ('quokka', ?)", (doc_id,))
    conn.execute("INSERT INTO scry__doc_seeded_question VALUES (?, 0, 'numbat?')", (doc_id,))
    conn.execute(
        "INSERT INTO scry__doc_seeded_question_fts(question, doc_id) VALUES ('numbat?', ?)",
        (doc_id,),
    )
    conn.execute(
        "INSERT INTO scry__rel(from_id, to_id, predicate) VALUES (?, ?, 'depends_on')",
        (doc_id, HAS_FILE),
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / ".scry" / "data").mkdir(parents=True)
    conn = sqlite3.connect(tmp_path / ".scry" / "data" / "project.db")
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)
    for doc_id in ALL:
        _add(conn, doc_id, "a.md" if doc_id == HAS_FILE else None)
    conn.commit()
    conn.close()
    ids = tmp_path / "ids.txt"
    ids.write_text(
        "\n".join([*GONE, "", f"  {HAS_FILE}  ", GONE[0], "task.nowhere~eeeeeeee"]) + "\n"
    )
    return tmp_path


def _state(root: Path) -> dict[str, list[str]]:
    """The doc ids every table and full-text index still holds."""
    conn = sqlite3.connect(root / ".scry" / "data" / "project.db")
    queries = {
        "doc": "SELECT id FROM scry__doc",
        "doc_fts": "SELECT id FROM scry__doc_fts WHERE scry__doc_fts MATCH 'zebracorn'",
        "tag": "SELECT doc_id FROM scry__doc_tag",
        "tag_fts": "SELECT doc_id FROM scry__doc_tag_fts WHERE scry__doc_tag_fts MATCH 'quokka'",
        "question": "SELECT doc_id FROM scry__doc_seeded_question",
        "question_fts": "SELECT doc_id FROM scry__doc_seeded_question_fts "
                        "WHERE scry__doc_seeded_question_fts MATCH 'numbat'",
        "rel": "SELECT from_id FROM scry__rel",
    }
    out = {k: sorted(r[0] for r in conn.execute(q)) for k, q in queries.items()}
    conn.execute("INSERT INTO scry__doc_fts(scry__doc_fts, rank) VALUES ('integrity-check', 1)")
    conn.close()
    return out


def _run(root: Path, *extra: str) -> int:
    return cli.main(["prune-docs", str(root), "--ids-file", str(root / "ids.txt"), *extra])


@pytest.fixture(autouse=True)
def _no_project_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCRY_PROJECT_ROOT", raising=False)


def test_deletes_only_listed_rows_without_a_file(project, capsys, monkeypatch):
    monkeypatch.setattr(prune, "_BATCH", 1)  # several transactions
    assert _run(project) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["listed"], out["deleted"], out["kept_with_file"], out["not_found"]) == (4, 2, 1, 1)
    assert _state(project) == {k: sorted([HAS_FILE, UNLISTED]) for k in _state(project)}


def test_dry_run_changes_nothing(project, capsys):
    before = _state(project)
    assert _run(project, "--dry-run") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["would_delete"] == 2 and "deleted" not in out
    assert _state(project) == before


def test_missing_index_is_not_created(tmp_path, capsys):
    (tmp_path / ".scry").mkdir()
    (tmp_path / "ids.txt").write_text("task.x~aaaaaaaa\n")
    assert _run(tmp_path) == 1
    assert not (tmp_path / ".scry" / "data" / "project.db").exists()
