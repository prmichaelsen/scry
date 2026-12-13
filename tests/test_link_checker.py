"""Tests for link checker: scry__link, stale/dangling/ambiguous warnings,
`scry links check` dry-run, and config-gated behaviour."""
from __future__ import annotations

from pathlib import Path

from scry.config import LinkFixConfig
from scry.service.link_checker import check_all_links_dry, check_links_for_file, upsert_links
from scry.service.link_extract import extract_links, LinkRef
from scry.service.surface import reindex_file, surface


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def _scry_entry(id_: str, path_in_project: str) -> str:
    """Minimal @scry.entry block."""
    kind, name = id_.split(".")[0], id_.split("~")[0]
    return (
        f"<!-- @scry.entry\n"
        f"id: {id_}\n"
        f"kind: {kind}\n"
        f"summary: test\n"
        f"status: active\n"
        f"weight: 0.5\n"
        f"@scry.entry.end -->\n"
        f"# {name}\n"
    )


# ---------------------------------------------------------------------------
# scry__link table
# ---------------------------------------------------------------------------

def test_link_table_populated_on_index(conn, project_tree):
    target_id = "spec.foo~1a2b3c4d"
    source = project_tree / "agent" / "docs" / "source.md"
    target = project_tree / "agent" / "spec" / f"{target_id}.md"
    _write(target, _scry_entry(target_id, f"agent/spec/{target_id}.md"))
    _write(source, f"[{target_id}](../spec/{target_id}.md)\n")

    surface(conn, project_root=project_tree)

    rows = conn.execute(
        "SELECT source_path, target_id, raw_target FROM scry__link"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["target_id"] == target_id
    assert rows[0]["source_path"] == "agent/docs/source.md"


def test_link_table_cleared_on_file_deletion(conn, project_tree):
    from scry.service.surface import handle_file_deletion
    target_id = "spec.foo~1a2b3c4d"
    source = project_tree / "agent" / "docs" / "source.md"
    target = project_tree / "agent" / "spec" / f"{target_id}.md"
    _write(target, _scry_entry(target_id, f"agent/spec/{target_id}.md"))
    _write(source, f"[{target_id}](../spec/{target_id}.md)\n")
    surface(conn, project_root=project_tree)

    # Simulate deletion
    handle_file_deletion(conn, "agent/docs/source.md")

    rows = conn.execute("SELECT * FROM scry__link").fetchall()
    assert rows == []


def test_link_table_updated_on_re_index(conn, project_tree):
    """When a file is re-indexed with a changed link, scry__link is updated."""
    target_id = "spec.foo~1a2b3c4d"
    source = project_tree / "agent" / "docs" / "source.md"
    target = project_tree / "agent" / "spec" / f"{target_id}.md"
    _write(target, _scry_entry(target_id, f"agent/spec/{target_id}.md"))
    _write(source, f"[{target_id}](../spec/{target_id}.md)\n")
    surface(conn, project_root=project_tree)

    # Remove link from file
    _write(source, "No links here.\n")
    reindex_file(conn, source, project_tree)

    rows = conn.execute("SELECT * FROM scry__link").fetchall()
    assert rows == []


# ---------------------------------------------------------------------------
# stale_link warnings
# ---------------------------------------------------------------------------

def test_stale_link_warning_written(conn, project_tree):
    target_id = "spec.foo~1a2b3c4d"
    # Index the doc at agent/spec/...
    target = project_tree / "agent" / "spec" / f"{target_id}.md"
    _write(target, _scry_entry(target_id, f"agent/spec/{target_id}.md"))
    surface(conn, project_root=project_tree)

    # Write a source that points to the WRONG path
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, f"[{target_id}](wrong/path.md)\n")
    reindex_file(conn, source, project_tree)

    warnings = conn.execute(
        "SELECT kind, marker_id, file_path FROM scry__warning WHERE kind = 'stale_link'"
    ).fetchall()
    assert len(warnings) == 1
    assert warnings[0]["marker_id"] == target_id
    assert warnings[0]["file_path"] == "agent/docs/source.md"


def test_stale_link_warning_cleared_when_link_fixed(conn, project_tree):
    target_id = "spec.foo~1a2b3c4d"
    target = project_tree / "agent" / "spec" / f"{target_id}.md"
    _write(target, _scry_entry(target_id, f"agent/spec/{target_id}.md"))
    surface(conn, project_root=project_tree)

    # Stale link
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, f"[{target_id}](wrong/path.md)\n")
    reindex_file(conn, source, project_tree)
    assert conn.execute("SELECT COUNT(*) AS n FROM scry__warning WHERE kind='stale_link'").fetchone()["n"] == 1

    # Fix the link: correct relative path from agent/docs/ to agent/spec/
    _write(source, f"[{target_id}](../spec/{target_id}.md)\n")
    reindex_file(conn, source, project_tree)
    assert conn.execute("SELECT COUNT(*) AS n FROM scry__warning WHERE kind='stale_link'").fetchone()["n"] == 0


# ---------------------------------------------------------------------------
# dangling_link warnings
# ---------------------------------------------------------------------------

def test_dangling_link_warning_for_unknown_id(conn, project_tree):
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, "[spec.notexist~deadbeef](foo.md)\n")
    surface(conn, project_root=project_tree)

    warnings = conn.execute(
        "SELECT kind, marker_id FROM scry__warning WHERE kind = 'dangling_link'"
    ).fetchall()
    assert len(warnings) == 1
    assert warnings[0]["marker_id"] == "spec.notexist~deadbeef"


# ---------------------------------------------------------------------------
# ambiguous_link warnings
# ---------------------------------------------------------------------------

def test_ambiguous_link_warning_when_id_has_two_paths(conn, project_tree):
    """When two files carry the same scry ID, links to that ID are ambiguous."""
    target_id = "spec.dup~12345678"
    file_a = project_tree / "agent" / "a.md"
    file_b = project_tree / "agent" / "b.md"
    _write(file_a, _scry_entry(target_id, "agent/a.md"))
    _write(file_b, _scry_entry(target_id, "agent/b.md"))
    surface(conn, project_root=project_tree)

    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, f"[{target_id}](foo.md)\n")
    reindex_file(conn, source, project_tree)

    warnings = conn.execute(
        "SELECT kind, marker_id FROM scry__warning WHERE kind = 'ambiguous_link'"
    ).fetchall()
    assert len(warnings) == 1
    assert warnings[0]["marker_id"] == target_id


# ---------------------------------------------------------------------------
# Links in inert contexts
# ---------------------------------------------------------------------------

def test_link_in_fenced_code_not_indexed(conn, project_tree):
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, "```\n[spec.foo~1a2b3c4d](foo.md)\n```\n")
    surface(conn, project_root=project_tree)

    rows = conn.execute("SELECT * FROM scry__link").fetchall()
    assert rows == []
    warnings = conn.execute(
        "SELECT * FROM scry__warning WHERE kind IN ('stale_link','dangling_link','ambiguous_link')"
    ).fetchall()
    assert warnings == []


# ---------------------------------------------------------------------------
# scry links check dry-run
# ---------------------------------------------------------------------------

def test_links_check_dry_run_writes_nothing(conn, project_tree):
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, "[spec.notexist~deadbeef](foo.md)\n")
    surface(conn, project_root=project_tree)

    before = conn.execute("SELECT COUNT(*) AS n FROM scry__warning").fetchone()["n"]
    findings = check_all_links_dry(conn, project_tree)
    after = conn.execute("SELECT COUNT(*) AS n FROM scry__warning").fetchone()["n"]

    # dry-run must not write to DB
    assert before == after
    assert any(f.kind == "DANGLING" for f in findings)


def test_links_check_dry_run_path_filter(conn, project_tree):
    """check_all_links_dry with paths= reads from disk, not scry__link."""
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, "[spec.notexist~deadbeef](foo.md)\n")
    # Don't surface — scry__link is empty

    findings = check_all_links_dry(
        conn, project_tree, paths=["agent/docs/source.md"]
    )
    assert any(f.kind == "DANGLING" for f in findings)


# ---------------------------------------------------------------------------
# Config: link_fix_mode = "off"
# ---------------------------------------------------------------------------

def test_link_fix_mode_off_skips_extraction(conn, project_tree):
    off_cfg = LinkFixConfig(mode="off")
    source = project_tree / "agent" / "docs" / "source.md"
    _write(source, "[spec.notexist~deadbeef](foo.md)\n")

    reindex_file(conn, source, project_tree, _link_fix_config=off_cfg)

    rows = conn.execute("SELECT * FROM scry__link").fetchall()
    assert rows == []
    warnings = conn.execute(
        "SELECT * FROM scry__warning WHERE kind IN ('stale_link','dangling_link','ambiguous_link')"
    ).fetchall()
    assert warnings == []


# ---------------------------------------------------------------------------
# Config: bad link_fix_mode
# ---------------------------------------------------------------------------

def test_bad_link_fix_mode_emits_config_error_warning(conn, project_tree):
    from scry.config import LinkFixConfig, _write_link_fix_config_error
    bad_cfg = LinkFixConfig(mode="lint", config_error="unknown link_fix_mode 'bogus'")

    # Emitting the error
    _write_link_fix_config_error(conn, bad_cfg.config_error, project_tree)
    conn.commit()

    warnings = conn.execute(
        "SELECT kind, message FROM scry__warning WHERE kind = 'link_fix_config_error'"
    ).fetchall()
    assert len(warnings) == 1
    assert "bogus" in warnings[0]["message"]
