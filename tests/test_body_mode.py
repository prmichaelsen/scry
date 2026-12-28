"""Tests for body_mode config, .scryignore, per-marker scopes, and scry_grep registration."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scry.config import (
    BodyConfig,
    MarkerScopes,
    ScopeGlobs,
    get_body_config,
    get_marker_scopes,
)
from scry.service.migration import run_migrations
from scry.service.surface import surface
from scry.tools import register_tools


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DOC_BLOCK = """\
<!-- @scry.entry
id: task.example~12345678
kind: task
summary: example
status: active
weight: 0.5
@scry.entry.end -->
"""

PLAIN_TEXT = "This is a plain text file with no markers.\n"


def _make_project(tmp_path: Path) -> Path:
    """Return a minimal project root with .scry dir."""
    (tmp_path / ".scry").mkdir()
    (tmp_path / "agent").mkdir()
    return tmp_path


def _write(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def _fresh_conn(tmp_path: Path) -> sqlite3.Connection:
    db = tmp_path / "test.db"
    c = sqlite3.connect(str(db))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    return c


class _FakeMCP:
    def __init__(self) -> None:
        self.registered: list[str] = []

    def tool(self, **_kwargs):
        def decorator(fn):
            self.registered.append(fn.__name__)
            return fn
        return decorator


def _register(marker_mode: str = "inline", body_mode: str = "on") -> list[str]:
    mcp = _FakeMCP()
    register_tools(mcp, marker_mode=marker_mode, body_mode=body_mode)  # type: ignore[arg-type]
    return mcp.registered


# ---------------------------------------------------------------------------
# body_mode config tests
# ---------------------------------------------------------------------------

def test_body_config_defaults_to_on_when_no_config(tmp_path: Path) -> None:
    cfg = get_body_config(tmp_path)
    assert cfg.mode == "on"
    assert cfg.scope.include == ["**"]
    assert cfg.scope.exclude == []


def test_body_config_reads_off_from_config(tmp_path: Path) -> None:
    scry_dir = tmp_path / ".scry"
    scry_dir.mkdir()
    (scry_dir / "config.toml").write_text('body_mode = "off"\n', encoding="utf-8")
    cfg = get_body_config(tmp_path)
    assert cfg.mode == "off"


def test_body_config_reads_scoped_with_includes(tmp_path: Path) -> None:
    scry_dir = tmp_path / ".scry"
    scry_dir.mkdir()
    (scry_dir / "config.toml").write_text(
        'body_mode = "scoped"\n\n[scope.body]\ninclude = ["agent/design/**"]\n',
        encoding="utf-8",
    )
    cfg = get_body_config(tmp_path)
    assert cfg.mode == "scoped"
    assert cfg.scope.include == ["agent/design/**"]
    assert cfg.scope.exclude == []


def test_body_config_invalid_value_defaults_to_on(tmp_path: Path) -> None:
    scry_dir = tmp_path / ".scry"
    scry_dir.mkdir()
    (scry_dir / "config.toml").write_text('body_mode = "bogus"\n', encoding="utf-8")
    cfg = get_body_config(tmp_path)
    assert cfg.mode == "on"


def test_marker_scopes_default_to_all(tmp_path: Path) -> None:
    scopes = get_marker_scopes(tmp_path)
    assert scopes.entry.include == ["**"]
    assert scopes.anchor.include == ["**"]
    assert scopes.bind.include == ["**"]


def test_marker_scopes_reads_entry_exclude(tmp_path: Path) -> None:
    scry_dir = tmp_path / ".scry"
    scry_dir.mkdir()
    (scry_dir / "config.toml").write_text(
        '[scope.entry]\nexclude = ["generated/**"]\n',
        encoding="utf-8",
    )
    scopes = get_marker_scopes(tmp_path)
    assert scopes.entry.exclude == ["generated/**"]
    # Unspecified scopes keep defaults
    assert scopes.anchor.include == ["**"]


# ---------------------------------------------------------------------------
# scry_grep registration tests
# ---------------------------------------------------------------------------

def test_body_mode_off_omits_scry_grep() -> None:
    registered = set(_register("inline", "off"))
    assert "scry_grep" not in registered


def test_body_mode_on_includes_scry_grep() -> None:
    registered = set(_register("inline", "on"))
    assert "scry_grep" in registered


def test_body_mode_scoped_includes_scry_grep() -> None:
    registered = set(_register("inline", "scoped"))
    assert "scry_grep" in registered


def test_marker_mode_off_always_includes_scry_grep() -> None:
    # marker_mode=off is "search only" — grep stays regardless of body_mode
    registered = set(_register("off", "on"))
    assert "scry_grep" in registered


# ---------------------------------------------------------------------------
# body_mode=off: surface does not write body-content scry__file rows
# ---------------------------------------------------------------------------

def test_body_mode_off_suppresses_body_indexing(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", PLAIN_TEXT)
    conn = _fresh_conn(tmp_path)
    body_cfg = BodyConfig(mode="off")
    surface(conn, project_root=root, _body_config=body_cfg)
    # Mtime-only stubs (body='', doc_id=NULL) are allowed — they let future
    # rescans skip unchanged files without re-parsing. The semantic of "off"
    # is "no body content stored", not "no rows at all".
    count = conn.execute(
        "SELECT COUNT(*) FROM scry__file WHERE body != '' OR doc_id IS NOT NULL"
    ).fetchone()[0]
    assert count == 0, f"Expected 0 body-content scry__file rows in off mode, got {count}"


def test_body_mode_off_cleanup_deletes_existing_rows(tmp_path: Path) -> None:
    """Body-content scry__file rows are deleted when body_mode switches to off."""
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", PLAIN_TEXT)
    conn = _fresh_conn(tmp_path)
    # First surface with body_mode=on (default) — row with body content is created.
    surface(conn, project_root=root, _body_config=BodyConfig(mode="on"), force=True)
    count_before = conn.execute("SELECT COUNT(*) FROM scry__file").fetchone()[0]
    assert count_before >= 1, "Expected at least one scry__file row after on-mode surface"
    # Second full surface with body_mode=off — body-content rows should be pruned.
    # Mtime stubs (body='') may remain to accelerate future rescans.
    surface(conn, project_root=root, _body_config=BodyConfig(mode="off"))
    count_after = conn.execute(
        "SELECT COUNT(*) FROM scry__file WHERE body != '' OR doc_id IS NOT NULL"
    ).fetchone()[0]
    assert count_after == 0, f"Expected 0 body-content scry__file rows after off-mode surface, got {count_after}"


# ---------------------------------------------------------------------------
# body_mode=scoped: only matching files are indexed
# ---------------------------------------------------------------------------

def test_body_mode_scoped_indexes_only_included_paths(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", PLAIN_TEXT)
    _write(root / "agent" / "reports" / "wake.md", PLAIN_TEXT)
    # agent/reports is excluded by _FILE_EXCLUDED_PATH_SEGMENTS already,
    # so test with a path that IS in scope vs a path that isn't.
    _write(root / "other" / "readme.md", PLAIN_TEXT)
    conn = _fresh_conn(tmp_path)
    body_cfg = BodyConfig(
        mode="scoped",
        scope=ScopeGlobs(include=["agent/design/**"], exclude=[]),
    )
    surface(conn, project_root=root, force=True, _body_config=body_cfg)
    # Only body-content rows reveal what's actually indexed.
    # Mtime-only stubs (body='', doc_id=NULL) are allowed for excluded files
    # and should not influence assertions about scope.
    rows = {r["path"] for r in conn.execute(
        "SELECT path FROM scry__file WHERE body != '' OR doc_id IS NOT NULL"
    ).fetchall()}
    # agent/design/doc.md should be body-indexed
    assert any("agent/design/doc.md" in p or p.endswith("doc.md") for p in rows), (
        f"Expected agent/design/doc.md in body-content scry__file rows, got: {rows}"
    )
    # other/readme.md should NOT have body content (it's out of scope)
    assert not any("other" in p for p in rows), (
        f"other/readme.md should not be in body-content scry__file rows, got: {rows}"
    )


def test_body_mode_scoped_prunes_out_of_scope_rows(tmp_path: Path) -> None:
    """Existing rows outside the scope are deleted on a full surface."""
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", PLAIN_TEXT)
    _write(root / "other" / "readme.md", PLAIN_TEXT)
    conn = _fresh_conn(tmp_path)
    # Initial surface with on-mode — both files get rows.
    surface(conn, project_root=root, force=True, _body_config=BodyConfig(mode="on"))
    before = {r["path"] for r in conn.execute("SELECT path FROM scry__file").fetchall()}
    assert any("other" in p for p in before), "Expected other/readme.md before pruning"
    # Surface with scoped — out-of-scope rows should be pruned.
    body_cfg = BodyConfig(
        mode="scoped",
        scope=ScopeGlobs(include=["agent/design/**"], exclude=[]),
    )
    surface(conn, project_root=root, _body_config=body_cfg)
    after = {r["path"] for r in conn.execute("SELECT path FROM scry__file").fetchall()}
    assert not any("other" in p for p in after), (
        f"other/readme.md should be pruned in scoped mode, remaining: {after}"
    )


# ---------------------------------------------------------------------------
# .scryignore: excluded files are not indexed
# ---------------------------------------------------------------------------

def test_scryignore_excludes_files_from_walk(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", DOC_BLOCK)
    _write(root / "agent" / "design" / "secret.md", PLAIN_TEXT)
    # Create a .scryignore that excludes secret.md
    (root / ".scryignore").write_text("agent/design/secret.md\n", encoding="utf-8")
    conn = _fresh_conn(tmp_path)
    surface(conn, project_root=root, force=True)
    # doc.md's marker should be indexed
    rows = {r["path"] for r in conn.execute("SELECT path FROM scry__file").fetchall()}
    # secret.md should not appear anywhere
    assert not any("secret.md" in p for p in rows), (
        f"secret.md should be excluded by .scryignore, got: {rows}"
    )
    # doc.md's @scry.entry marker IS indexed (markers, not body, since body goes to scry__file
    # but plain-text body is indexed in scry__file when in scope)


def test_scryignore_excludes_markers_from_index(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "included.md", DOC_BLOCK)
    # Create a second file with a marker that is scryignored
    ignored_doc = """\
<!-- @scry.entry
id: task.ignored~abcd1234
kind: task
summary: ignored doc
status: active
weight: 0.5
@scry.entry.end -->
"""
    _write(root / "agent" / "design" / "ignored.md", ignored_doc)
    (root / ".scryignore").write_text("agent/design/ignored.md\n", encoding="utf-8")
    conn = _fresh_conn(tmp_path)
    surface(conn, project_root=root, force=True)
    # included.md's marker should be indexed
    included = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert included is not None, "task.example~12345678 from included.md should be indexed"
    # ignored.md's marker should NOT be indexed
    ignored = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.ignored~abcd1234'"
    ).fetchone()
    assert ignored is None, "task.ignored~abcd1234 from scryignored file should not be indexed"


def test_scryignore_in_subdirectory(tmp_path: Path) -> None:
    """A .scryignore in a subdirectory excludes files relative to that dir."""
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", PLAIN_TEXT)
    _write(root / "agent" / "cache" / "big.md", PLAIN_TEXT)
    # Place .scryignore in agent/
    (root / "agent" / ".scryignore").write_text("cache/**\n", encoding="utf-8")
    conn = _fresh_conn(tmp_path)
    body_cfg = BodyConfig(mode="on")
    surface(conn, project_root=root, force=True, _body_config=body_cfg)
    rows = {r["path"] for r in conn.execute("SELECT path FROM scry__file").fetchall()}
    assert not any("cache" in p for p in rows), (
        f"agent/cache/ should be excluded by subdirectory .scryignore, got: {rows}"
    )


# ---------------------------------------------------------------------------
# per-marker scopes: entry/anchor/bind filtering
# ---------------------------------------------------------------------------

def test_marker_scope_entry_exclude_skips_doc_upsert(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", DOC_BLOCK)
    conn = _fresh_conn(tmp_path)
    scopes = MarkerScopes(
        entry=ScopeGlobs(include=["**"], exclude=["agent/design/**"]),
    )
    surface(conn, project_root=root, force=True, _marker_scopes=scopes)
    row = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert row is None, "Entry in excluded scope should not be indexed"


def test_marker_scope_entry_include_allows_doc_upsert(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    _write(root / "agent" / "design" / "doc.md", DOC_BLOCK)
    conn = _fresh_conn(tmp_path)
    scopes = MarkerScopes(
        entry=ScopeGlobs(include=["agent/**"], exclude=[]),
    )
    surface(conn, project_root=root, force=True, _marker_scopes=scopes)
    row = conn.execute(
        "SELECT id FROM scry__doc WHERE id = 'task.example~12345678'"
    ).fetchone()
    assert row is not None, "Entry in included scope should be indexed"
