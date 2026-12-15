"""Tests for scry repair service and scry_repair_fts MCP tool."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from scry.service.migration import run_migrations
from scry.service.repair import repair_fts
from scry.tools.scry_repair_fts import scry_repair_fts


def _run(coro):
    return asyncio.run(coro)


def _migrated_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)
    return conn


# ---------------------------------------------------------------------------
# repair_fts — happy path
# ---------------------------------------------------------------------------

def test_repair_fts_ok_on_empty_migrated_db(tmp_path):
    db = tmp_path / "project.db"
    conn = _migrated_db(db)
    conn.close()

    # Open a new connection and pass it in.
    conn2 = sqlite3.connect(str(db))
    conn2.row_factory = sqlite3.Row
    result = repair_fts(conn=conn2)
    conn2.close()

    assert result["ok"] is True
    assert result["error"] is None
    # All six FTS tables should have been rebuilt.
    assert "scry__doc_fts" in result["rebuilt"]
    assert "scry__anchor_fts" in result["rebuilt"]
    assert "scry__bind_fts" in result["rebuilt"]
    assert "scry__file_fts" in result["rebuilt"]
    assert "scry__doc_tag_fts" in result["rebuilt"]
    assert "scry__doc_seeded_question_fts" in result["rebuilt"]


def test_repair_fts_opens_its_own_conn_when_none_given(tmp_path):
    db = tmp_path / "project.db"
    conn = _migrated_db(db)
    conn.close()

    # Patch get_db to return a connection to our test DB.
    def _fake_get_db():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    with patch("scry.service.repair.get_db", _fake_get_db):
        result = repair_fts()

    assert result["ok"] is True
    assert result["error"] is None


def test_repair_fts_ok_with_data(tmp_path):
    """Repair with actual doc rows — FTS tables populated from source."""
    db = tmp_path / "project.db"
    conn = _migrated_db(db)
    # Insert a doc and a tag.
    conn.execute(
        "INSERT INTO scry__doc (id, kind, status, weight, summary, "
        "rationale, applies, current_path, content_hash) VALUES "
        "(?, 'design', 'active', 1.0, 'summary', 'r', 'a', 'x.md', 'abc')",
        ("design.test~deadbeef",),
    )
    conn.execute(
        "INSERT INTO scry__doc_tag (doc_id, tag) VALUES (?, ?)",
        ("design.test~deadbeef", "topic:test"),
    )
    conn.commit()

    result = repair_fts(conn=conn)
    conn.close()

    assert result["ok"] is True


# ---------------------------------------------------------------------------
# repair_fts — integrity check gate
# ---------------------------------------------------------------------------

def test_repair_fts_fails_when_integrity_check_nonok(tmp_path):
    db = tmp_path / "project.db"

    class _BadConn:
        def execute(self, sql, *a, **kw):
            class _C:
                def fetchone(self):
                    if "integrity_check" in sql:
                        return ("*** page 5: btreeInitPage() ***",)
                    return (0,)
            return _C()

        def commit(self):
            pass

        def close(self):
            pass

    result = repair_fts(conn=_BadConn())  # type: ignore[arg-type]

    assert result["ok"] is False
    assert result["error"] is not None
    assert "integrity_check" in result["error"]


# ---------------------------------------------------------------------------
# scry_repair_fts MCP tool (async wrapper)
# ---------------------------------------------------------------------------

def test_scry_repair_fts_tool_ok(tmp_path):
    db = tmp_path / "project.db"
    conn = _migrated_db(db)
    conn.close()

    def _fake_get_db():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    with patch("scry.service.repair.get_db", _fake_get_db):
        out = _run(scry_repair_fts())

    result = json.loads(out)
    assert result["ok"] is True
    assert result["error"] is None
    assert isinstance(result["rebuilt"], list)
    assert len(result["rebuilt"]) > 0


# ---------------------------------------------------------------------------
# FTS probe in scry_db_health
# ---------------------------------------------------------------------------

def test_db_health_reports_fts_probe_ok_on_migrated_db(tmp_path):
    """scry_db_health should report fts_probe='ok' on a healthy migrated DB."""
    from scry.tools.scry_db_health import scry_db_health

    db = tmp_path / "project.db"
    conn = _migrated_db(db)
    conn.close()

    def _fake_get_db_readonly():
        # Read-only mirror of get_db_readonly() — no PRAGMA journal_mode.
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        c.execute("PRAGMA busy_timeout = 30000")
        c.row_factory = sqlite3.Row
        return c

    absent_hb = db.parent / ".scry" / "runtime" / "watcher_heartbeat"
    absent_idx_hb = db.parent / ".scry" / "runtime" / "index_heartbeat"

    with patch("scry.tools.scry_db_health.get_db_readonly", _fake_get_db_readonly), \
         patch("scry.config.get_db_path", return_value=db), \
         patch("scry.config.get_project_root", return_value=db.parent), \
         patch("scry.tools._staleness.get_heartbeat_path", return_value=absent_hb), \
         patch("scry.tools._staleness.get_index_heartbeat_path", return_value=absent_idx_hb):
        out = _run(scry_db_health())

    result = json.loads(out)
    assert result["status"] == "ok"
    assert result["fts_probe"] == "ok"
    assert result["fts_probe_error"] is None


def test_db_health_reports_corrupt_on_fts_vtable_failure(tmp_path):
    """An FTS vtable OperationalError sets status=corrupt and fts_probe=failed."""
    from scry.tools.scry_db_health import scry_db_health

    db = tmp_path / "project.db"

    class _FaultyFTSConn:
        def execute(self, sql, *a, **kw):
            class _C:
                def __init__(self, sql_):
                    self._sql = sql_

                def fetchone(self):
                    if "integrity_check" in self._sql:
                        return ("ok",)
                    if "scry__doc_fts" in self._sql:
                        raise sqlite3.OperationalError(
                            "vtable constructor failed: scry__doc_fts"
                        )
                    return (0,)

            return _C(sql)

        def close(self):
            pass

    with patch("scry.tools.scry_db_health.get_db_readonly", return_value=_FaultyFTSConn()), \
         patch("scry.config.get_db_path", return_value=db):
        out = _run(scry_db_health())

    result = json.loads(out)
    assert result["status"] == "corrupt"
    assert result["fts_probe"] == "failed"
    assert result["fts_probe_error"] is not None
    assert "scry__doc_fts" in result["fts_probe_error"]


def test_db_health_fts_probe_null_on_locked_db(tmp_path):
    """When the DB is locked, fts_probe stays null (never reached)."""
    from scry.tools.scry_db_health import scry_db_health

    db = tmp_path / "project.db"

    def _raises_lock():
        raise sqlite3.OperationalError("database is locked")

    with patch("scry.tools.scry_db_health.get_db_readonly", side_effect=_raises_lock), \
         patch("scry.config.get_db_path", return_value=db):
        out = _run(scry_db_health())

    result = json.loads(out)
    assert result["status"] == "locked"
    assert result["fts_probe"] is None
