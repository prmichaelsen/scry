"""body_mode, [scope.body] and marker scopes hold on the watcher's path.

The watcher calls ``reindex_file(conn, path, root)`` with no settings; the
row it writes must match what the surface walk and the sweep write.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scry.service.migration import run_migrations
from scry.service.surface import reindex_file, surface
from scry.service.sweep import sweep

CONFIG = """\
body_mode = "scoped"

[scope.body]
include = ["agent/lessons/**"]

[scope.entry]
include = ["agent/lessons/**"]
"""

ENTRY = """\
<!-- @scry.entry
id: task.example~12345678
kind: task
summary: example
status: active
weight: 0.5
@scry.entry.end -->
Some prose.
"""


def _project(root: Path, config: str = CONFIG) -> Path:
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
    r = conn.execute(
        "SELECT path, doc_id, body, content_hash, last_modified "
        "FROM scry__file WHERE path = ?",
        (rel,),
    ).fetchone()
    return None if r is None else tuple(r)


def test_watcher_call_applies_body_scope(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    reindex_file(conn, _write(root / "agent/reports2/out.txt", "outside\n"), root)
    reindex_file(conn, _write(root / "agent/lessons/in.txt", "inside\n"), root)

    assert _row(conn, "agent/reports2/out.txt")[2] == ""
    assert _row(conn, "agent/lessons/in.txt")[2] == "inside\n"


def test_watcher_call_blanks_text_stored_earlier(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    f = _write(root / "notes/out.txt", "stored by an older watcher\n")
    conn.execute(
        "INSERT INTO scry__file(path, doc_id, body, content_hash, last_modified) "
        "VALUES ('notes/out.txt', NULL, 'stored by an older watcher', 'x', '1.0')"
    )
    reindex_file(conn, f, root)

    assert _row(conn, "notes/out.txt")[2] == ""
    hits = conn.execute(
        "SELECT COUNT(*) FROM scry__file_fts WHERE scry__file_fts MATCH 'older'"
    ).fetchone()[0]
    assert hits == 0


def test_watcher_call_honours_body_mode_off(tmp_path: Path) -> None:
    root = _project(tmp_path / "p", 'body_mode = "off"\n')
    conn = _conn(tmp_path / "db")
    reindex_file(conn, _write(root / "a.txt", "text\n"), root)

    assert _row(conn, "a.txt")[2] == ""


def test_watcher_call_applies_entry_scope(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    conn = _conn(tmp_path / "db")
    reindex_file(conn, _write(root / "agent/design/out.md", ENTRY), root)
    assert conn.execute("SELECT COUNT(*) FROM scry__doc").fetchone()[0] == 0

    reindex_file(conn, _write(root / "agent/lessons/in.md", ENTRY), root)
    assert conn.execute("SELECT COUNT(*) FROM scry__doc").fetchone()[0] == 1


@pytest.mark.parametrize(
    "rel",
    [
        "agent/reports2/plain.txt",      # outside [scope.body]
        "agent/lessons/plain.txt",       # inside
        "agent/lessons/inbox/msg.txt",   # built-in body exclusion
        "agent/lessons/.env.local",      # secret by path, not ignored
    ],
)
def test_row_is_the_same_on_every_write_path(tmp_path: Path, rel: str) -> None:
    root = _project(tmp_path / "p")
    f = _write(root / rel, "some text\n")

    watcher = _conn(tmp_path / "watcher.db")
    reindex_file(watcher, f, root)
    walk = _conn(tmp_path / "surface.db")
    surface(walk, project_root=root)
    swept = _conn(tmp_path / "sweep.db")
    sweep(swept, root, ["agent"])

    assert _row(watcher, rel) == _row(walk, rel) == _row(swept, rel)


def test_ignored_file_gets_no_row_from_the_watcher_call(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    _write(root / ".gitignore", "*.stderr\n")
    conn = _conn(tmp_path / "db")
    reindex_file(conn, _write(root / "agent/lessons/x.stderr", "noise\n"), root)

    assert _row(conn, "agent/lessons/x.stderr") is None


def test_unquoted_date_in_extras_does_not_abort_the_walk(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    entry = ENTRY.replace("weight: 0.5\n", "weight: 0.5\nextras:\n  decided_at: 2026-12-18\n")
    _write(root / "agent/lessons/dated.md", entry)
    conn = _conn(tmp_path / "db")
    surface(conn, project_root=root)

    extras = conn.execute("SELECT extras FROM scry__doc").fetchone()[0]
    assert extras == '{"decided_at":"2026-12-18"}'
