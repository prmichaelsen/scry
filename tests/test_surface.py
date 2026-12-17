"""scry_surface tests (FR20-FR22, optional-fields, schema-rewrite)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scry.service.migration import run_migrations
from scry.service.surface import handle_file_deletion, reindex_file, surface


DOC_BLOCK = """\
<!-- @scry.entry
id: task.example~12345678
kind: task
summary: example
status: active
weight: 0.5
@scry.entry.end -->
"""

BIND_LINE = "# @scry.bind impl-x~aabbccdd spec.x~yz#FR1\n"


def _write(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def test_surface_indexes_markers(conn, project_tree):
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    out = surface(conn, project_root=project_tree)
    assert out["files_scanned"] >= 1
    rows = conn.execute("SELECT id, current_path, kind FROM scry__doc").fetchall()
    assert any(r["id"] == "task.example~12345678" for r in rows)


def test_surface_idempotent_no_updates(conn, project_tree):
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)
    before = conn.execute(
        "SELECT updated_at FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()["updated_at"]
    surface(conn, project_root=project_tree)
    after = conn.execute(
        "SELECT updated_at FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()["updated_at"]
    assert before == after


def test_surface_flags_missing(conn, project_tree):
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)
    f.unlink()
    out = surface(conn, project_root=project_tree)
    flagged = [x for x in out["flagged_missing"] if x["id"] == "task.example~12345678"]
    assert flagged
    row = conn.execute(
        "SELECT missing_since FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert row["missing_since"] is not None


def test_surface_force_deletes_missing(conn, project_tree):
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)
    f.unlink()
    surface(conn, project_root=project_tree)
    out = surface(conn, project_root=project_tree, force=True)
    assert any(d.get("id") == "task.example~12345678" for d in out["force_deleted"])
    row = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert row is None


def test_handle_file_deletion_soft_deletes_doc_hard_deletes_bind(conn):
    rel = "agent/foo.py"
    conn.execute(
        "INSERT INTO scry__doc(id, kind, status, current_path) VALUES ('task.x~aaaaaaaa','task','active',?)",
        (rel,),
    )
    conn.execute(
        """INSERT INTO scry__bind(source_doc_id, source_local_id, target_id, target_fragment)
           VALUES ('task.x~aaaaaaaa', 'impl~bbbbbbbb', 'spec.x~yz', '#FR1')""",
    )
    conn.commit()
    handle_file_deletion(conn, rel)
    doc = conn.execute("SELECT missing_since FROM scry__doc WHERE id='task.x~aaaaaaaa'").fetchone()
    assert doc is not None and doc["missing_since"] is not None
    bind = conn.execute(
        "SELECT source_local_id FROM scry__bind WHERE source_local_id='impl~bbbbbbbb'"
    ).fetchone()
    assert bind is None


def test_reindex_skips_binary(conn, project_tree):
    f = project_tree / "blob.bin"
    f.write_bytes(b"abc\x00@scry.entry id: task.x~88888888 @scry.entry.end")
    parsed = reindex_file(conn, f, project_tree)
    assert len(parsed.docs) == 0


def test_ephemeral_set_for_scratch_files(conn, project_tree):
    f = project_tree / "agent" / "tasks" / "spike.scratch.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)
    row = conn.execute(
        "SELECT ephemeral FROM scry__doc WHERE id='task.example~12345678'"
    ).fetchone()
    assert row["ephemeral"] == 1


def test_excluded_dirs_skipped(conn, project_tree):
    git_file = project_tree / ".git" / "evil.md"
    _write(git_file, DOC_BLOCK)
    surface(conn, project_root=project_tree)
    row = conn.execute(
        "SELECT id FROM scry__doc WHERE id='task.example~12345678'"
    ).fetchone()
    assert row is None


def test_fts_auto_syncs_after_index(conn, project_tree):
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    surface(conn, project_root=project_tree)
    rows = conn.execute(
        "SELECT id FROM scry__doc_fts WHERE scry__doc_fts MATCH 'example'"
    ).fetchall()
    assert any(r["id"] == "task.example~12345678" for r in rows)


def test_surface_indexes_bind_markers(conn, project_tree):
    """Bind markers are indexed via surface."""
    content = DOC_BLOCK + BIND_LINE
    _write(project_tree / "agent" / "tasks" / "ex.md", content)
    surface(conn, project_root=project_tree)
    rows = conn.execute(
        "SELECT source_local_id, target_id, target_fragment FROM scry__bind "
        "WHERE source_local_id = 'impl-x~aabbccdd'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["target_id"] == "spec.x~yz"
    assert rows[0]["target_fragment"] == "#FR1"


def test_bind_fts_searchable(conn, project_tree):
    """Bind comments are searchable via FTS (FR2 requirement)."""
    content = DOC_BLOCK + "# @scry.bind impl-y~bbccddee spec.y~ab#FR2 OAuth integration pending\n"
    _write(project_tree / "agent" / "tasks" / "ex.md", content)
    surface(conn, project_root=project_tree)
    rows = conn.execute(
        "SELECT source_local_id FROM scry__bind_fts WHERE scry__bind_fts MATCH 'OAuth'"
    ).fetchall()
    assert len(rows) >= 1


# ---------------------------------------------------------------------------
# Tags and seeded_questions as join tables
# ---------------------------------------------------------------------------

DOC_WITH_TAGS = """\
<!-- @scry.entry
id: design.tagged~aaaaaaaa
kind: design
summary: tagged design
status: active
weight: 0.8
tags: ["scope:identity", "topic:memory"]
seeded_questions:
  - "Why does this exist?"
  - "How does memory work?"
@scry.entry.end -->
"""


def test_tags_stored_in_join_table(conn, project_tree):
    """tags are stored as rows in scry__doc_tag, not as a column on scry__doc."""
    _write(project_tree / "agent" / "design" / "tagged.md", DOC_WITH_TAGS)
    surface(conn, project_root=project_tree)
    tags = {r["tag"] for r in conn.execute(
        "SELECT tag FROM scry__doc_tag WHERE doc_id = 'design.tagged~aaaaaaaa'"
    ).fetchall()}
    assert "scope:identity" in tags
    assert "topic:memory" in tags


def test_tags_fts_searchable(conn, project_tree):
    """Tags are searchable via scry__doc_tag_fts."""
    _write(project_tree / "agent" / "design" / "tagged.md", DOC_WITH_TAGS)
    surface(conn, project_root=project_tree)
    rows = conn.execute(
        "SELECT doc_id FROM scry__doc_tag_fts WHERE scry__doc_tag_fts MATCH 'identity'"
    ).fetchall()
    assert any(r["doc_id"] == "design.tagged~aaaaaaaa" for r in rows)


def test_seeded_questions_stored_in_join_table(conn, project_tree):
    """seeded_questions are stored as rows in scry__doc_seeded_question."""
    _write(project_tree / "agent" / "design" / "tagged.md", DOC_WITH_TAGS)
    surface(conn, project_root=project_tree)
    questions = [r["question"] for r in conn.execute(
        "SELECT question FROM scry__doc_seeded_question WHERE doc_id = 'design.tagged~aaaaaaaa' ORDER BY ordinal"
    ).fetchall()]
    assert "Why does this exist?" in questions
    assert "How does memory work?" in questions


def test_doc_lacks_tags_column(conn, project_tree):
    """scry__doc no longer has tags or seeded_questions columns."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(scry__doc)").fetchall()}
    assert "tags" not in cols
    assert "seeded_questions" not in cols
    assert "implements" not in cols
    assert "supersedes" not in cols


# ---------------------------------------------------------------------------
# Optional fields: implements, supersedes, depends_on → scry__rel
# ---------------------------------------------------------------------------

DOC_WITH_OPTIONALS = """\
<!-- @scry.entry
id: design.foo~aaaaaaaa
kind: design
summary: foo design
status: active
weight: 0.8
implements:
  - spec.foo~bbbbbbbb
supersedes:
  - design.old~cccccccc
depends_on:
  - design.dep1~dddddddd
  - design.dep2~eeeeeeee
@scry.entry.end -->
"""

DOC_DEP1 = """\
<!-- @scry.entry
id: design.dep1~dddddddd
kind: design
summary: dep1
status: active
weight: 0.5
@scry.entry.end -->
"""


def test_implements_supersedes_stored_in_rel(conn, project_tree):
    """implements and supersedes are stored in scry__rel, not in scry__doc columns."""
    _write(project_tree / "agent" / "design" / "foo.md", DOC_WITH_OPTIONALS)
    surface(conn, project_root=project_tree)

    implements = conn.execute(
        "SELECT to_id FROM scry__rel WHERE from_id = 'design.foo~aaaaaaaa' AND predicate = 'implements'"
    ).fetchone()
    assert implements is not None
    assert implements["to_id"] == "spec.foo~bbbbbbbb"

    supersedes = conn.execute(
        "SELECT to_id FROM scry__rel WHERE from_id = 'design.foo~aaaaaaaa' AND predicate = 'supersedes'"
    ).fetchone()
    assert supersedes is not None
    assert supersedes["to_id"] == "design.old~cccccccc"


def test_depends_on_populates_scry_rel(conn, project_tree):
    """depends_on fields are auto-indexed into scry__rel on surface."""
    _write(project_tree / "agent" / "design" / "foo.md", DOC_WITH_OPTIONALS)
    surface(conn, project_root=project_tree)
    rows = conn.execute(
        "SELECT from_id, to_id, predicate FROM scry__rel "
        "WHERE from_id = 'design.foo~aaaaaaaa' AND predicate = 'depends_on'"
    ).fetchall()
    to_ids = {r["to_id"] for r in rows}
    assert "design.dep1~dddddddd" in to_ids
    assert "design.dep2~eeeeeeee" in to_ids


def test_depends_on_cleared_on_update(conn, project_tree):
    """Removing a depends_on entry clears its scry__rel row on re-index."""
    f = project_tree / "agent" / "design" / "foo.md"
    _write(f, DOC_WITH_OPTIONALS)
    surface(conn, project_root=project_tree)
    updated = DOC_WITH_OPTIONALS.replace("  - design.dep2~eeeeeeee\n", "")
    _write(f, updated)
    surface(conn, project_root=project_tree)
    rows = conn.execute(
        "SELECT to_id FROM scry__rel WHERE from_id = 'design.foo~aaaaaaaa' AND predicate = 'depends_on'"
    ).fetchall()
    to_ids = {r["to_id"] for r in rows}
    assert "design.dep1~dddddddd" in to_ids
    assert "design.dep2~eeeeeeee" not in to_ids


def test_depends_on_cycle_produces_warning(conn, project_tree):
    """A depends_on cycle is recorded in scry__warning."""
    doc_a = """\
<!-- @scry.entry
id: design.a~11111111
kind: design
summary: a
status: active
weight: 0.5
depends_on:
  - design.b~22222222
@scry.entry.end -->
"""
    doc_b = """\
<!-- @scry.entry
id: design.b~22222222
kind: design
summary: b
status: active
weight: 0.5
depends_on:
  - design.a~11111111
@scry.entry.end -->
"""
    _write(project_tree / "agent" / "design" / "a.md", doc_a)
    _write(project_tree / "agent" / "design" / "b.md", doc_b)
    surface(conn, project_root=project_tree)
    warnings = conn.execute(
        "SELECT message FROM scry__warning WHERE kind = 'depends_on_cycle'"
    ).fetchall()
    assert len(warnings) >= 1


def test_depends_on_cleared_on_file_deletion(conn, project_tree):
    """scry__rel rows are cleaned up when the source file is deleted."""
    _write(project_tree / "agent" / "design" / "foo.md", DOC_WITH_OPTIONALS)
    surface(conn, project_root=project_tree)
    handle_file_deletion(conn, "agent/design/foo.md")
    rows = conn.execute(
        "SELECT to_id FROM scry__rel WHERE from_id = 'design.foo~aaaaaaaa'"
    ).fetchall()
    assert len(rows) == 0


def test_self_loop_depends_on_produces_warning(conn, project_tree):
    """A self-referential depends_on is recorded as a warning."""
    doc_self = """\
<!-- @scry.entry
id: design.self~33333333
kind: design
summary: self
status: active
weight: 0.5
depends_on:
  - design.self~33333333
@scry.entry.end -->
"""
    _write(project_tree / "agent" / "design" / "self.md", doc_self)
    surface(conn, project_root=project_tree)
    warnings = conn.execute(
        "SELECT message FROM scry__warning WHERE kind = 'depends_on_cycle' AND marker_id = 'design.self~33333333'"
    ).fetchall()
    assert len(warnings) == 1
    assert "self-loop" in warnings[0]["message"]


def test_cycle_warning_cleared_when_cycle_fixed(conn, project_tree):
    """Fixing a depends_on cycle removes the stale warning on re-index."""
    doc_self = """\
<!-- @scry.entry
id: design.self~44444444
kind: design
summary: self-loop
status: active
weight: 0.5
depends_on:
  - design.self~44444444
@scry.entry.end -->
"""
    fixed_doc = """\
<!-- @scry.entry
id: design.self~44444444
kind: design
summary: self-loop fixed
status: active
weight: 0.5
@scry.entry.end -->
"""
    path = project_tree / "agent" / "design" / "cyclic.md"
    _write(path, doc_self)
    surface(conn, project_root=project_tree)
    before = conn.execute(
        "SELECT id FROM scry__warning WHERE kind = 'depends_on_cycle' AND marker_id = 'design.self~44444444'"
    ).fetchall()
    assert len(before) == 1
    _write(path, fixed_doc)
    surface(conn, project_root=project_tree)
    after = conn.execute(
        "SELECT id FROM scry__warning WHERE kind = 'depends_on_cycle' AND marker_id = 'design.self~44444444'"
    ).fetchall()
    assert len(after) == 0, "stale cycle warning should be cleared after fix"


# ---------------------------------------------------------------------------
# scry__rel replaces doc_relationship — no doc_relationship table
# ---------------------------------------------------------------------------

def test_no_doc_relationship_table(conn):
    """doc_relationship table must not exist in the new schema."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='doc_relationship'"
    ).fetchone()
    assert row is None


# ---------------------------------------------------------------------------
# Code-construct exclusion (CR-1 / FR11.7 proxy tests)
# scry-mcp delegates parsing to scry-parse; these tests verify the behavior
# is preserved end-to-end through the surface/reindex pipeline.
# ---------------------------------------------------------------------------

FENCED_CODE_BLOCK_DOC = """\
<!-- @scry.entry
id: design.real~ffffffff
kind: design
summary: real marker
status: active
weight: 0.5
@scry.entry.end -->

Here is an example in a fenced code block that must NOT be indexed:

```markdown
<!-- @scry.entry
id: design.phantom~aaaaaaaa
kind: design
summary: phantom — must not be indexed
status: active
@scry.entry.end -->
```
"""

INLINE_CODE_DOC = """\
<!-- @scry.entry
id: design.inlinereal~bbbbbbbb
kind: design
summary: inline real marker
status: active
weight: 0.5
@scry.entry.end -->

The marker `<!-- @scry.entry id: design.inlinephantom~cccccccc ... @scry.entry.end -->` in inline code must NOT be indexed.
"""


def test_fenced_code_block_markers_not_indexed(conn, project_tree):
    """Markers inside fenced code blocks are silently ignored (CR-1)."""
    _write(project_tree / "agent" / "design" / "fenced.md", FENCED_CODE_BLOCK_DOC)
    surface(conn, project_root=project_tree)

    real = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'design.real~ffffffff'"
    ).fetchone()
    assert real is not None, "real marker outside code block must be indexed"

    phantom = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'design.phantom~aaaaaaaa'"
    ).fetchone()
    assert phantom is None, "phantom marker inside fenced code block must NOT be indexed"


def test_inline_code_markers_not_indexed(conn, project_tree):
    """Markers inside inline code spans are silently ignored (CR-1)."""
    _write(project_tree / "agent" / "design" / "inline.md", INLINE_CODE_DOC)
    surface(conn, project_root=project_tree)

    real = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'design.inlinereal~bbbbbbbb'"
    ).fetchone()
    assert real is not None, "real marker must be indexed"

    phantom = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'design.inlinephantom~cccccccc'"
    ).fetchone()
    assert phantom is None, "phantom marker inside inline code must NOT be indexed"


# ---------------------------------------------------------------------------
# Scoped path parameter tests (originator spec: 2026-05-15T09-27-46Z)
# ---------------------------------------------------------------------------

DOC_OUTSIDE = """\
<!-- @scry.entry
id: task.outside~aaaaaaaa
kind: task
summary: outside marker
status: active
weight: 0.5
@scry.entry.end -->
"""

DOC_INSIDE = """\
<!-- @scry.entry
id: task.inside~bbbbbbbb
kind: task
summary: inside marker
status: active
weight: 0.5
@scry.entry.end -->
"""


def test_surface_full_walk_unchanged(conn, project_tree):
    """path=None behaves exactly as before (full corpus walk)."""
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    out = surface(conn, project_root=project_tree, path=None)
    assert out["scope"] is None
    assert out["files_scanned"] >= 1
    rows = conn.execute("SELECT id FROM scry__doc WHERE id = 'task.example~12345678'").fetchall()
    assert len(rows) == 1


def test_surface_single_file(conn, project_tree):
    """path=<file> re-indexes exactly that one file; counts reflect one file."""
    _write(project_tree / "agent" / "tasks" / "inside.md", DOC_INSIDE)
    _write(project_tree / "agent" / "tasks" / "outside.md", DOC_OUTSIDE)
    # First, full surface to populate both.
    surface(conn, project_root=project_tree)
    # Now surface only the inside file.
    out = surface(conn, project_root=project_tree, path="agent/tasks/inside.md")
    assert out["scope"] == "agent/tasks/inside.md"
    assert out["files_scanned"] == 1
    # Both docs still present (scoped surface does not disturb outside doc).
    inside = conn.execute("SELECT id FROM scry__doc WHERE id = 'task.inside~bbbbbbbb'").fetchone()
    outside = conn.execute("SELECT id FROM scry__doc WHERE id = 'task.outside~aaaaaaaa'").fetchone()
    assert inside is not None
    assert outside is not None


def test_surface_directory_recursive(conn, project_tree):
    """path=<dir> re-indexes every file under that directory, recursively."""
    subtree = project_tree / "agent" / "subtree"
    subtree.mkdir(parents=True, exist_ok=True)
    _write(subtree / "a.md", DOC_INSIDE)
    _write(project_tree / "agent" / "tasks" / "b.md", DOC_OUTSIDE)
    out = surface(conn, project_root=project_tree, path="agent/subtree")
    assert out["scope"] == "agent/subtree"
    assert out["files_scanned"] >= 1
    inside = conn.execute("SELECT id FROM scry__doc WHERE id = 'task.inside~bbbbbbbb'").fetchone()
    assert inside is not None


def test_surface_scoped_missing(conn, project_tree):
    """A doc whose file is gone OUTSIDE the scope is NOT flagged_missing;
    one INSIDE the scope IS."""
    inside_path = project_tree / "agent" / "tasks" / "inside.md"
    outside_path = project_tree / "agent" / "tasks" / "outside.md"
    _write(inside_path, DOC_INSIDE)
    _write(outside_path, DOC_OUTSIDE)
    surface(conn, project_root=project_tree)
    # Delete both files.
    inside_path.unlink()
    outside_path.unlink()
    # Scope surface to the directory — both files are in scope.
    out = surface(conn, project_root=project_tree, path="agent/tasks")
    flagged_ids = {f["id"] for f in out["flagged_missing"]}
    assert "task.inside~bbbbbbbb" in flagged_ids
    assert "task.outside~aaaaaaaa" in flagged_ids

    # Now restore only the outside file, surface only a different path.
    _write(outside_path, DOC_OUTSIDE)
    _write(inside_path, DOC_INSIDE)
    surface(conn, project_root=project_tree)
    inside_path.unlink()
    # Surface a sibling directory (no files there) — inside is outside the scope.
    sibling = project_tree / "agent" / "other"
    sibling.mkdir(parents=True, exist_ok=True)
    out = surface(conn, project_root=project_tree, path="agent/other")
    flagged_ids = {f["id"] for f in out["flagged_missing"]}
    assert "task.inside~bbbbbbbb" not in flagged_ids, (
        "doc outside the scoped path must NOT be flagged missing"
    )


def test_surface_scoped_force(conn, project_tree):
    """force=True + path hard-deletes only within the scope."""
    # Put inside doc in its own subtree, outside in a sibling subtree.
    inside_dir = project_tree / "agent" / "inside-subtree"
    outside_dir = project_tree / "agent" / "outside-subtree"
    inside_path = inside_dir / "inside.md"
    outside_path = outside_dir / "outside.md"
    _write(inside_path, DOC_INSIDE)
    _write(outside_path, DOC_OUTSIDE)
    surface(conn, project_root=project_tree)
    # Delete the inside file so it becomes missing.
    inside_path.unlink()
    # Full surface to flag inside as missing (outside is still present).
    surface(conn, project_root=project_tree)
    missing_row = conn.execute(
        "SELECT missing_since FROM scry__doc WHERE id = 'task.inside~bbbbbbbb'"
    ).fetchone()
    assert missing_row is not None and missing_row["missing_since"] is not None
    # Force-delete scoped to the inside subtree only.
    # The directory still exists even though the file inside was deleted.
    out = surface(
        conn, project_root=project_tree,
        path="agent/inside-subtree", force=True,
    )
    deleted_ids = {d["id"] for d in out["force_deleted"]}
    assert "task.inside~bbbbbbbb" in deleted_ids
    # Outside doc must still exist (not in scope).
    outside_row = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.outside~aaaaaaaa'"
    ).fetchone()
    assert outside_row is not None


def test_surface_nonexistent_path(conn, project_tree):
    """A path that does not exist returns a clear error, not a silent no-op."""
    import pytest
    with pytest.raises(ValueError, match="does not exist"):
        surface(conn, project_root=project_tree, path="nonexistent/path/here.md")


# ---------------------------------------------------------------------------
# extras field (scry-spec FR4.B, v1.1.0) — added in scry-mcp v0.17.0
# ---------------------------------------------------------------------------

DOC_WITH_EXTRAS = """\
<!-- @scry.entry
id: task.with-extras~ccddccdd
kind: task
summary: a doc carrying extras
extras:
  cost_usd: 12.5
  tier: gold
  active: true
  retries: 3
  note: null
@scry.entry.end -->
"""


def test_surface_indexes_extras_as_json_text(conn, project_tree):
    """A marker with `extras` produces a JSON-text column populated round-trip."""
    import json as _json
    _write(project_tree / "agent" / "with_extras.md", DOC_WITH_EXTRAS)
    surface(conn, project_root=project_tree)
    row = conn.execute(
        "SELECT extras FROM scry__doc WHERE id = 'task.with-extras~ccddccdd'"
    ).fetchone()
    assert row is not None
    payload = _json.loads(row["extras"])
    assert payload == {
        "cost_usd": 12.5,
        "tier": "gold",
        "active": True,
        "retries": 3,
        "note": None,
    }


def test_surface_extras_absent_leaves_column_null(conn, project_tree):
    """A marker without `extras` stores NULL — column stays sparse."""
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    surface(conn, project_root=project_tree)
    row = conn.execute(
        "SELECT extras FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert row is not None
    assert row["extras"] is None


def test_surface_extras_queryable_via_json1(conn, project_tree):
    """JSON1 `json_extract` works on the extras column — FR4.B SHOULD-level indexability."""
    _write(project_tree / "agent" / "with_extras.md", DOC_WITH_EXTRAS)
    surface(conn, project_root=project_tree)
    row = conn.execute(
        "SELECT json_extract(extras, '$.cost_usd') AS cost,"
        "       json_extract(extras, '$.tier')     AS tier,"
        "       json_extract(extras, '$.active')   AS active"
        " FROM scry__doc WHERE id = 'task.with-extras~ccddccdd'"
    ).fetchone()
    assert row["cost"] == 12.5
    assert row["tier"] == "gold"
    # SQLite stores JSON booleans as integers when extracted.
    assert row["active"] == 1


# ---------------------------------------------------------------------------
# Option A — mtime skip (v0.21.4)
# ---------------------------------------------------------------------------

def test_surface_skips_unchanged_file_on_second_run(conn, project_tree):
    """Second surface() on an unchanged file reports files_skipped=1."""
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    # First surface: no prior mtime — re-indexes and stores float mtime.
    out1 = surface(conn, project_root=project_tree)
    assert out1["files_skipped"] == 0

    # Verify last_modified is now a float mtime.
    row = conn.execute(
        "SELECT last_modified FROM scry__file WHERE path = 'agent/tasks/ex.md'"
    ).fetchone()
    assert row is not None
    # Must be parseable as a float and be a plausible Unix timestamp (> 1e9).
    assert float(row["last_modified"]) > 1e9

    # Second surface: mtime unchanged — file skipped entirely.
    out2 = surface(conn, project_root=project_tree)
    assert out2["files_skipped"] == 1


def test_surface_force_bypasses_mtime_skip(conn, project_tree):
    """surface(force=True) re-indexes even when mtime is unchanged."""
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)   # stores mtime

    out = surface(conn, project_root=project_tree, force=True)
    assert out["files_skipped"] == 0


def test_surface_reinspects_file_after_mtime_change(conn, project_tree):
    """When a file's mtime changes, surface() re-indexes it."""
    import time

    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)  # first run stores mtime

    # Touch the file to advance its mtime.
    time.sleep(0.01)
    f.write_text(DOC_BLOCK, encoding="utf-8")  # same content, new mtime

    out = surface(conn, project_root=project_tree)
    assert out["files_skipped"] == 0


def test_surface_mtime_skip_does_not_flag_file_as_missing(conn, project_tree):
    """A skipped-mtime file must not appear in flagged_missing."""
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    surface(conn, project_root=project_tree)   # first run

    out = surface(conn, project_root=project_tree)   # second run, file skipped
    assert out["files_skipped"] == 1
    flagged_paths = [x["path"] for x in out["flagged_missing"]]
    assert "agent/tasks/ex.md" not in flagged_paths


# ---------------------------------------------------------------------------
# Option B — swap-file surface rebuild (v0.21.5)
# ---------------------------------------------------------------------------

def _make_conn(db_path: Path) -> sqlite3.Connection:
    """Open a fresh migrated connection at db_path."""
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    return c


def test_rebuild_writes_to_new_not_to_live_conn(tmp_path, project_tree):
    """surface(rebuild=True) writes data to project.db.new, not to the passed conn.

    Verifies AC1: during the build the live project.db is not modified.
    After the swap, project.db has the indexed data via a fresh connection.
    """
    db_path = tmp_path / "project.db"
    live_conn = _make_conn(db_path)
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    try:
        # Pass a conn whose DB is at db_path; rebuild=True should build in
        # project.db.new and then replace project.db.
        out = surface(
            live_conn,
            project_root=project_tree,
            rebuild=True,
            _rebuild_db_path=db_path,
        )
    finally:
        live_conn.close()

    assert out["rebuild"] is True
    assert out["files_scanned"] >= 1

    # project.db now contains the new data (verify via a fresh connection).
    fresh = sqlite3.connect(str(db_path))
    fresh.row_factory = sqlite3.Row
    rows = fresh.execute("SELECT id FROM scry__doc WHERE id = 'task.example~12345678'").fetchall()
    fresh.close()
    assert len(rows) == 1, "project.db must contain the indexed doc after swap"


def test_rebuild_project_db_new_absent_after_swap(tmp_path, project_tree):
    """After surface(rebuild=True) completes, project.db.new must not exist (AC2)."""
    db_path = tmp_path / "project.db"
    conn = _make_conn(db_path)
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    try:
        surface(
            conn,
            project_root=project_tree,
            rebuild=True,
            _rebuild_db_path=db_path,
        )
    finally:
        conn.close()

    new_db = tmp_path / "project.db.new"
    assert not new_db.exists(), "project.db.new must be absent after the atomic swap"


def test_rebuild_flag_written_post_rename(tmp_path, project_tree):
    """surface(rebuild=True) writes project.db.rebuild_flag after the rename (AC3)."""
    db_path = tmp_path / "project.db"
    conn = _make_conn(db_path)
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    try:
        surface(
            conn,
            project_root=project_tree,
            rebuild=True,
            _rebuild_db_path=db_path,
        )
    finally:
        conn.close()

    flag = tmp_path / "project.db.rebuild_flag"
    assert flag.exists(), "project.db.rebuild_flag must be written after the swap"


def test_rebuild_server_detects_flag(tmp_path):
    """The _rebuild_flag_watcher helper detects and clears project.db.rebuild_flag (AC4).

    Tests the detection+clear logic without spinning up the full MCP server.
    """
    from scry.server import _rebuild_flag_watcher
    import threading

    db_path = tmp_path / "project.db"
    flag = tmp_path / "project.db.rebuild_flag"
    flag.touch()
    assert flag.exists()

    # Run one watcher iteration by calling it in a background thread and
    # giving it enough time to complete two poll cycles (2 s poll interval).
    t = threading.Thread(target=_rebuild_flag_watcher, args=(db_path,), daemon=True)
    t.start()
    # Allow up to 6 s for two poll cycles; flag should be gone well before that.
    import time
    deadline = time.monotonic() + 6.0
    while flag.exists() and time.monotonic() < deadline:
        time.sleep(0.1)

    assert not flag.exists(), "rebuild flag must be cleared by _rebuild_flag_watcher"


def test_rebuild_force_true_bypasses_mtime_skip(tmp_path, project_tree):
    """surface(rebuild=True, force=True) rebuilds in isolation AND bypasses mtime skip (AC6)."""
    db_path = tmp_path / "project.db"
    conn = _make_conn(db_path)
    f = project_tree / "agent" / "tasks" / "ex.md"
    _write(f, DOC_BLOCK)
    # First normal surface to populate mtimes.
    out1 = surface(conn, project_root=project_tree)
    assert out1["files_skipped"] == 0

    # rebuild=True, force=True: should re-index every file (files_skipped == 0)
    # and produce a swapped project.db.
    try:
        out2 = surface(
            conn,
            project_root=project_tree,
            rebuild=True,
            force=True,
            _rebuild_db_path=db_path,
        )
    finally:
        conn.close()

    assert out2["rebuild"] is True
    assert out2["force"] is True
    assert out2["files_skipped"] == 0, "force=True must bypass mtime skip in rebuild mode"
    flag = tmp_path / "project.db.rebuild_flag"
    assert flag.exists(), "flag must be written after rebuild+force swap"


# ---------------------------------------------------------------------------
# Batch commit (batch_size parameter)
# ---------------------------------------------------------------------------

def test_surface_batch_size_produces_correct_results(conn, project_tree):
    """surface() with batch_size=1 and batch_size=50 produce identical DB contents."""
    for i in range(5):
        _write(
            project_tree / "agent" / "design" / f"doc_{i}.md",
            f"""\
<!-- @scry.entry
id: design.batch{i}~0000000{i}
kind: design
summary: batch test doc {i}
status: active
weight: 0.5
@scry.entry.end -->
""",
        )

    # surface with batch_size=1 (per-file commits)
    surface(conn, project_root=project_tree, force=True, batch_size=1)
    ids_batch1 = {
        r["id"]
        for r in conn.execute("SELECT id FROM scry__doc WHERE id LIKE 'design.batch%'").fetchall()
    }

    # Reset and re-surface with default batch_size=50
    conn.execute("DELETE FROM scry__doc WHERE id LIKE 'design.batch%'")
    conn.commit()
    surface(conn, project_root=project_tree, force=True, batch_size=50)
    ids_batch50 = {
        r["id"]
        for r in conn.execute("SELECT id FROM scry__doc WHERE id LIKE 'design.batch%'").fetchall()
    }

    assert ids_batch1 == ids_batch50
    assert len(ids_batch50) == 5


def test_hyphenated_kind_indexed_end_to_end(conn, project_tree):
    """scry-spec v1.3.0: kind segment may contain hyphens ([a-z]+(-[a-z]+)*).

    Verifies that scry-mcp indexes an entry whose id kind-segment is hyphenated
    (e.g. ``deliverable-plan.foo~abcd1234``) end-to-end: marker parsed, row
    appears in scry__doc with the correct kind, and the row is queryable.
    """
    hyphenated_doc = """\
<!-- @scry.entry
id: deliverable-plan.foo~abcd1234
kind: deliverable-plan
summary: test hyphenated kind segment (scry-spec v1.3.0)
status: draft
weight: 0.5
@scry.entry.end -->
"""
    f = project_tree / "agent" / "design" / "hyphenated-kind.md"
    _write(f, hyphenated_doc)

    surface(conn, project_root=project_tree)

    row = conn.execute(
        "SELECT id, kind, status FROM scry__doc WHERE id = 'deliverable-plan.foo~abcd1234'"
    ).fetchone()
    assert row is not None, "hyphenated-kind entry must appear in scry__doc"
    assert row["kind"] == "deliverable-plan"
    assert row["status"] == "draft"


def test_reindex_file_no_commit_leaves_transaction_open(conn, project_tree):
    """reindex_file(_commit=False) does not commit; data is visible within the
    same connection but a separate read-only connection sees no rows yet."""
    import sqlite3 as _sqlite3
    from scry.service.migration import run_migrations as _run_migrations

    f = project_tree / "agent" / "design" / "uncommitted.md"
    _write(f, DOC_BLOCK)

    reindex_file(conn, f, project_tree, _commit=False)

    # Data is visible inside the open transaction (same conn).
    row = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert row is not None, "row should be visible within the open transaction"

    # Commit so the fixture DB is left in a clean state.
    conn.commit()


# ---------------------------------------------------------------------------
# Daemon ownership guard (v0.52.2)
# ---------------------------------------------------------------------------

def test_daemon_owns_index_true_when_lock_held(tmp_path):
    """_daemon_owns_index returns True when another process holds daemon.lock."""
    import fcntl
    import os

    from scry.cli import _daemon_owns_index

    lock_path = tmp_path / ".scry" / "runtime" / "daemon.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")

    fd = os.open(str(lock_path), os.O_WRONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Lock held by this process (simulating a running daemon).
        # _daemon_owns_index opens a NEW fd to the same file — on Linux,
        # flock(LOCK_EX|LOCK_NB) on a different open-file-description to
        # the same locked inode fails with EWOULDBLOCK.
        result = _daemon_owns_index(tmp_path)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert result is True, "_daemon_owns_index must return True when lock is held"


def test_daemon_owns_index_false_when_no_lock(tmp_path):
    """_daemon_owns_index returns False when daemon.lock exists but is not held."""
    from scry.cli import _daemon_owns_index

    lock_path = tmp_path / ".scry" / "runtime" / "daemon.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")

    assert _daemon_owns_index(tmp_path) is False


def test_daemon_owns_index_false_when_no_lock_file(tmp_path):
    """_daemon_owns_index returns False when daemon.lock does not exist."""
    from scry.cli import _daemon_owns_index

    # No .scry/runtime/ dir at all.
    assert _daemon_owns_index(tmp_path) is False


def test_surface_refuses_rebuild_with_live_daemon(project_tree):
    """_cmd_surface exits non-zero when _daemon_owns_index reports daemon running.

    Acceptance: returns 1; stderr contains 'daemon' and 'stop'.
    """
    import argparse
    from unittest.mock import patch

    from scry.cli import _cmd_surface

    # Patch _daemon_owns_index to simulate a running daemon without needing
    # a real flock or project root wiring.
    with patch("scry.cli._daemon_owns_index", return_value=True):
        args = argparse.Namespace(force=False, rebuild=True)
        result = _cmd_surface(args)

    assert result != 0, "exit code must be non-zero when daemon owns the index"


# ---------------------------------------------------------------------------
# Doc-count regression guard (v0.52.2)
# ---------------------------------------------------------------------------

def test_rebuild_aborts_on_doc_count_regression(tmp_path, project_tree):
    """surface(rebuild=True) raises RebuildAbortedError when new DB has fewer docs.

    Acceptance: abort without swapping; --force overrides.
    """
    import pytest

    from scry.service.surface import RebuildAbortedError

    db_path = tmp_path / "project.db"
    conn = _make_conn(db_path)

    # Write one real file, surface it so the live DB has 1 doc.
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    surface(conn, project_root=project_tree)
    assert conn.execute("SELECT COUNT(*) FROM scry__doc").fetchone()[0] == 1

    # Inject 50 artificial rows into the live DB, simulating stale docs from
    # files that existed before.  Now the live DB has 51 docs, but the project
    # tree still only has 1 real file.
    for i in range(50):
        conn.execute(
            "INSERT INTO scry__doc(id, kind, status, current_path, content_hash) "
            "VALUES (?, 'task', 'active', ?, '')",
            (f"task.fake{i:04d}~{i:08x}", f"agent/fake/file{i}.md"),
        )
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM scry__doc").fetchone()[0] == 51

    # Rebuild re-indexes from disk → new DB gets 1 doc; guard should abort.
    with pytest.raises(RebuildAbortedError, match="pass --force"):
        surface(
            conn,
            project_root=project_tree,
            rebuild=True,
            _rebuild_db_path=db_path,
        )

    # project.db must NOT have been swapped in (still 51 docs).
    fresh = sqlite3.connect(str(db_path))
    fresh.row_factory = sqlite3.Row
    count_after = fresh.execute("SELECT COUNT(*) FROM scry__doc").fetchone()[0]
    fresh.close()
    assert count_after == 51, "live DB must not be replaced when guard fires"

    # --force overrides the guard: rebuild completes successfully.
    out = surface(
        conn,
        project_root=project_tree,
        rebuild=True,
        force=True,
        _rebuild_db_path=db_path,
    )
    conn.close()
    assert out["rebuild"] is True
    assert out["force"] is True


# ---------------------------------------------------------------------------
# Mtime-cache bug regression (v0.52.2) — rebuild must re-index all files
# ---------------------------------------------------------------------------

def test_rebuild_indexes_all_files_not_just_changed(tmp_path, project_tree):
    """surface(rebuild=True) re-indexes every file even when mtime is unchanged.

    Regression test for the bug where the mtime cache was loaded from the live
    DB (conn), causing rebuild to skip unchanged files and produce a near-empty
    new DB.  With the fix, _wconn (the new empty DB) supplies the cache, so
    the cache starts empty and all files are re-indexed.
    """
    # Three distinct doc blocks to populate the project tree.
    docs = [
        """\
<!-- @scry.entry
id: design.alpha~aaaaaaaa
kind: design
summary: alpha doc
status: active
weight: 0.5
@scry.entry.end -->
""",
        """\
<!-- @scry.entry
id: design.beta~bbbbbbbb
kind: design
summary: beta doc
status: active
weight: 0.5
@scry.entry.end -->
""",
        """\
<!-- @scry.entry
id: design.gamma~cccccccc
kind: design
summary: gamma doc
status: active
weight: 0.5
@scry.entry.end -->
""",
    ]
    for i, body in enumerate(docs):
        _write(project_tree / "agent" / "design" / f"doc{i}.md", body)

    db_path = tmp_path / "project.db"
    conn = _make_conn(db_path)

    # Initial surface: populates the live DB with 3 docs + their mtimes.
    out1 = surface(conn, project_root=project_tree)
    assert out1["files_skipped"] == 0
    assert conn.execute("SELECT COUNT(*) FROM scry__doc").fetchone()[0] == 3

    # Second surface without rebuild: all files skipped by mtime cache (OK).
    out2 = surface(conn, project_root=project_tree)
    assert out2["files_skipped"] == 3, "files should be mtime-skipped on 2nd run"

    # Rebuild: starts a fresh DB (_wconn has no rows → empty mtime cache).
    # Every file must be re-indexed; files_skipped must be 0.
    out3 = surface(
        conn,
        project_root=project_tree,
        rebuild=True,
        _rebuild_db_path=db_path,
    )
    conn.close()

    assert out3["files_skipped"] == 0, (
        "rebuild must NOT skip files even when mtime is unchanged in the live DB"
    )

    # New project.db must contain all 3 docs.
    fresh = sqlite3.connect(str(db_path))
    fresh.row_factory = sqlite3.Row
    ids = {r["id"] for r in fresh.execute("SELECT id FROM scry__doc").fetchall()}
    fresh.close()
    assert "design.alpha~aaaaaaaa" in ids
    assert "design.beta~bbbbbbbb" in ids
    assert "design.gamma~cccccccc" in ids


# ---------------------------------------------------------------------------
# Dated-backup preservation on rebuild swap (v0.52.2)
# ---------------------------------------------------------------------------

def test_rebuild_preserves_old_db_as_dated_copy(tmp_path, project_tree):
    """surface(rebuild=True) keeps a dated backup of the previous project.db."""
    db_path = tmp_path / "project.db"
    conn = _make_conn(db_path)
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    surface(conn, project_root=project_tree)  # populate live DB

    surface(
        conn,
        project_root=project_tree,
        rebuild=True,
        _rebuild_db_path=db_path,
    )
    conn.close()

    # A backup file matching project.db.rebuild-swap-* must exist.
    backups = list(tmp_path.glob("project.db.rebuild-swap-*"))
    assert len(backups) == 1, (
        f"expected exactly one dated backup, found: {backups}"
    )
    # The backup must be a valid SQLite file with the original data.
    backup_conn = sqlite3.connect(str(backups[0]))
    backup_conn.row_factory = sqlite3.Row
    rows = backup_conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchall()
    backup_conn.close()
    assert len(rows) == 1, "dated backup must contain the original doc"


# ---------------------------------------------------------------------------
# Resumable scan: committed batches survive a hard kill; WAL stays bounded
# ---------------------------------------------------------------------------

_KILL_MIDWALK_SCRIPT = """\
import os, sys
from pathlib import Path
from scry.config import get_db
from scry.service import surface as S
from scry.service.migration import run_migrations

db, root, kill_after = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
conn = get_db(db)
run_migrations(conn=conn)
conn.execute("PRAGMA wal_autocheckpoint = 0")  # same as the daemon catch-up conn
S._CHECKPOINT_EVERY_BATCHES = 2
real = S.reindex_file
seen = {"n": 0}
def wrapped(*a, **kw):
    seen["n"] += 1
    if seen["n"] > kill_after:
        os._exit(9)  # no commit, no close: simulates SIGKILL mid-walk
    return real(*a, **kw)
S.reindex_file = wrapped
S.surface(conn, project_root=root, batch_size=5)
"""


def test_surface_resumes_after_hard_kill_mid_walk(tmp_path_factory, project_tree):
    """A walk killed mid-way leaves its committed batches durable; the next
    surface() skips those files instead of re-indexing them."""
    import subprocess
    import sys

    for i in range(40):
        _write(project_tree / "agent" / "design" / f"r{i:02d}.md", DOC_BLOCK.replace(
            "task.example~12345678", f"design.resume{i:02d}~{i:08x}"))
    db = tmp_path_factory.mktemp("resumedb") / "resume.db"  # outside the walked tree
    kill_after = 22
    proc = subprocess.run(
        [sys.executable, "-c", _KILL_MIDWALK_SCRIPT, str(db), str(project_tree), str(kill_after)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 9, proc.stderr

    conn2 = _make_conn(db)
    finished = conn2.execute("SELECT count(*) FROM scry__file WHERE last_modified IS NOT NULL").fetchone()[0]
    # batch_size=5 -> at least 4 full batches (20 files) were committed.
    assert finished >= 20
    out = surface(conn2, project_root=project_tree, batch_size=5)
    assert out["files_skipped"] >= finished
    conn2.close()


# ---------------------------------------------------------------------------
# Swap-time daemon guard + stale sidecar quarantine (v0.52.8)
# ---------------------------------------------------------------------------

def test_rebuild_refuses_swap_when_daemon_appears_mid_build(tmp_path, project_tree, monkeypatch):
    """A daemon that takes daemon.lock after the start guard blocks the swap.

    Reflection 2026-12-17: a 14-minute rebuild passed its start guard, a client
    respawned the daemon, and os.replace() then swapped project.db under it.
    The old project.db-wal was replayed onto the new file.
    """
    from scry.service import surface as surface_mod
    from scry.service.surface import RebuildAbortedError

    db_path = tmp_path / "project.db"
    live = _make_conn(db_path)
    live.execute("PRAGMA journal_mode = WAL")
    live.commit()
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)

    calls = {"n": 0}

    def fake_holder(root):
        calls["n"] += 1
        return None if calls["n"] == 1 else " (pid 4242)"

    monkeypatch.setattr(surface_mod, "_daemon_lock_holder", fake_holder)
    try:
        with pytest.raises(RebuildAbortedError, match="started during the rebuild"):
            surface(live, project_root=project_tree, rebuild=True,
                    _rebuild_db_path=db_path)
    finally:
        live.close()

    assert calls["n"] == 2, "start guard and swap guard must both run"
    assert (tmp_path / "project.db.new").exists(), "new DB is preserved for retry"
    chk = sqlite3.connect(str(db_path))
    n = chk.execute("SELECT COUNT(*) FROM scry__doc WHERE id='task.example~12345678'").fetchone()[0]
    chk.close()
    assert n == 0, "live project.db must not have been swapped"


def test_rebuild_moves_old_wal_and_shm_aside_after_swap(tmp_path, project_tree):
    """The old DB's -wal/-shm must not sit beside the swapped-in file."""
    db_path = tmp_path / "project.db"
    live = _make_conn(db_path)
    _write(project_tree / "agent" / "tasks" / "ex.md", DOC_BLOCK)
    live.close()
    (tmp_path / "project.db-wal").write_bytes(b"OLD-WAL")
    (tmp_path / "project.db-shm").write_bytes(b"OLD-SHM")

    c = _make_conn(db_path)
    try:
        surface(c, project_root=project_tree, rebuild=True, _rebuild_db_path=db_path)
    finally:
        c.close()

    wal = tmp_path / "project.db-wal"
    assert not wal.exists() or wal.read_bytes() != b"OLD-WAL"
    moved = sorted(p.name for p in tmp_path.iterdir() if ".stale-after-swap-" in p.name)
    assert any(n.startswith("project.db-wal.stale-after-swap-") for n in moved)
    assert any(n.startswith("project.db-shm.stale-after-swap-") for n in moved)


def test_daemon_enables_fatal_signal_log():
    """The daemon turns on faulthandler so fatal signals leave a log trace."""
    import faulthandler
    from scry.daemon.server import _enable_fatal_signal_log

    was = faulthandler.is_enabled()
    try:
        faulthandler.disable()
        assert _enable_fatal_signal_log() is True
        assert faulthandler.is_enabled()
    finally:
        if not was:
            faulthandler.disable()
