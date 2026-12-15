"""Tests for watcher staleness detection.

Covers:
- _staleness.py: read_watcher_heartbeat(), watcher_status_fields(),
  build_stale_warning()
- DaemonServer: _HeartbeatThread writes the heartbeat file
- scry_sql / scry_grep: stale warning propagation
- scry_db_health: watcher fields and "stale" status
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from scry.tools._staleness import (
    INDEX_STALE_THRESHOLD_SECS,
    STALE_THRESHOLD_SECS,
    build_stale_warning,
    index_status_fields,
    read_index_heartbeat,
    read_watcher_heartbeat,
    watcher_status_fields,
)
from scry.daemon.server import WATCHER_HEARTBEAT_INTERVAL_SECS, _HeartbeatThread


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_heartbeat(path: Path, age_secs: float) -> None:
    """Write a heartbeat file with a timestamp `age_secs` seconds in the past."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(tz=timezone.utc) - timedelta(seconds=age_secs)
    path.write_text(ts.strftime("%Y-%m-%dT%H:%M:%SZ"), encoding="utf-8")


def _write_index_heartbeat(path: Path, age_secs: float) -> None:
    """Write an index-activity heartbeat file `age_secs` seconds in the past."""
    _write_heartbeat(path, age_secs)  # same format


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# read_watcher_heartbeat
# ---------------------------------------------------------------------------

class TestReadWatcherHeartbeat:
    def test_absent_file_returns_none(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            alive_at, age_secs = read_watcher_heartbeat(tmp_path)
        assert alive_at is None
        assert age_secs is None

    def test_fresh_heartbeat_returns_small_age(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=5)
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            alive_at, age_secs = read_watcher_heartbeat(tmp_path)
        assert alive_at is not None
        assert age_secs is not None
        assert age_secs < 30  # well under threshold

    def test_stale_heartbeat_returns_large_age(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=300)
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            _, age_secs = read_watcher_heartbeat(tmp_path)
        assert age_secs is not None
        assert age_secs >= 290  # clock drift tolerance

    def test_garbage_file_returns_none(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.write_text("not-a-timestamp", encoding="utf-8")
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            alive_at, age_secs = read_watcher_heartbeat(tmp_path)
        assert alive_at is None
        assert age_secs is None

    def test_accepts_z_suffix(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.write_text("2026-12-14T20:00:00Z", encoding="utf-8")
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            alive_at, _ = read_watcher_heartbeat(tmp_path)
        assert alive_at is not None
        assert alive_at.tzinfo is not None


# ---------------------------------------------------------------------------
# watcher_status_fields
# ---------------------------------------------------------------------------

class TestWatcherStatusFields:
    def test_absent(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            fields = watcher_status_fields(tmp_path)
        assert fields["watcher_status"] == "absent"
        assert fields["watcher_alive_at"] is None
        assert fields["watcher_age_secs"] is None

    def test_ok(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=10)
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            fields = watcher_status_fields(tmp_path)
        assert fields["watcher_status"] == "ok"
        assert fields["watcher_alive_at"] is not None
        assert fields["watcher_age_secs"] < STALE_THRESHOLD_SECS

    def test_stale(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=STALE_THRESHOLD_SECS + 60)
        with patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            fields = watcher_status_fields(tmp_path)
        assert fields["watcher_status"] == "stale"
        assert fields["watcher_age_secs"] >= STALE_THRESHOLD_SECS


# ---------------------------------------------------------------------------
# build_stale_warning
# ---------------------------------------------------------------------------

class TestBuildStaleWarning:
    def test_format_under_a_minute(self):
        w = build_stale_warning(45)
        assert "45s" in w
        assert "[scry-index-warning]" in w

    def test_format_over_a_minute(self):
        w = build_stale_warning(130)
        assert "2m" in w
        assert "[scry-index-warning]" in w

    def test_format_many_minutes(self):
        w = build_stale_warning(1260)  # 21 minutes
        assert "21m" in w


# ---------------------------------------------------------------------------
# _HeartbeatThread
# ---------------------------------------------------------------------------

class TestHeartbeatThread:
    def test_writes_heartbeat_on_start(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        t = _HeartbeatThread(hb, interval_secs=600)
        t.start()
        # Give the thread time to write the initial heartbeat.
        deadline = time.monotonic() + 2.0
        while not hb.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        t.stop()
        assert hb.exists(), "heartbeat file should be written on thread start"

    def test_heartbeat_contains_iso_timestamp(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        t = _HeartbeatThread(hb, interval_secs=600)
        t.start()
        deadline = time.monotonic() + 2.0
        while not hb.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        t.stop()
        content = hb.read_text(encoding="utf-8").strip()
        # Must parse as an ISO timestamp.
        parsed = datetime.fromisoformat(content.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None

    def test_stop_unblocks_quickly(self, tmp_path):
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        t = _HeartbeatThread(hb, interval_secs=600)
        t.start()
        # Wait for first write.
        deadline = time.monotonic() + 2.0
        while not hb.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        start = time.monotonic()
        t.stop()
        t.join(timeout=3.0)
        elapsed = time.monotonic() - start
        # stop() should unblock well before the 600s interval.
        assert elapsed < 2.0, f"stop() took {elapsed:.1f}s — event not set?"
        assert not t.is_alive()


# ---------------------------------------------------------------------------
# scry_db_health: watcher fields
# ---------------------------------------------------------------------------

class TestScryDbHealthWatcherFields:
    """scry_db_health should include watcher_* fields and set status=stale."""

    def _call_health(self, db_path: Path, heartbeat_path: Path | None) -> dict:
        """Call scry_db_health with custom DB and optional heartbeat path."""
        import sqlite3
        from scry.service.migration import run_migrations
        from scry.tools.scry_db_health import scry_db_health

        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        run_migrations(conn=c)
        c.close()

        def _fake_get_db_readonly():
            if db_path.exists():
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
            else:
                conn = sqlite3.connect(str(db_path), timeout=30)
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.row_factory = sqlite3.Row
            return conn

        with patch("scry.tools.scry_db_health.get_db_readonly", _fake_get_db_readonly), \
             patch("scry.config.get_db_path", return_value=db_path), \
             patch("scry.config.get_project_root", return_value=db_path.parent), \
             patch(
                 "scry.tools._staleness.get_heartbeat_path",
                 return_value=heartbeat_path or db_path.parent / ".scry/runtime/watcher_heartbeat",
             ):
            return json.loads(_run(scry_db_health()))

    def test_absent_heartbeat_watcher_status_absent(self, tmp_path):
        db = tmp_path / "project.db"
        result = self._call_health(db, heartbeat_path=None)
        # No heartbeat file → watcher_status=absent, overall status stays ok
        assert result["watcher_status"] == "absent"
        assert result["status"] == "ok"
        assert result["watcher_alive_at"] is None

    def test_ok_heartbeat_watcher_status_ok(self, tmp_path):
        db = tmp_path / "project.db"
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=5)
        result = self._call_health(db, heartbeat_path=hb)
        assert result["watcher_status"] == "ok"
        assert result["status"] == "ok"
        assert result["watcher_age_secs"] < STALE_THRESHOLD_SECS

    def test_stale_heartbeat_sets_status_stale(self, tmp_path):
        db = tmp_path / "project.db"
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=STALE_THRESHOLD_SECS + 120)
        result = self._call_health(db, heartbeat_path=hb)
        assert result["watcher_status"] == "stale"
        assert result["status"] == "stale"
        assert result["error"] is not None
        assert "120s" in result["error"] or "threshold" in result["error"]

    def test_corrupt_db_takes_priority_over_stale_watcher(self, tmp_path):
        """status=corrupt should not be downgraded to stale."""
        from scry.tools.scry_db_health import scry_db_health

        db = tmp_path / "project.db"
        db.write_bytes(b"NOT_A_SQLITE_DB_HEADER" + b"\x00" * 200)
        hb = tmp_path / ".scry" / "runtime" / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=STALE_THRESHOLD_SECS + 120)

        def _raises():
            raise Exception("file is not a database")

        with patch("scry.tools.scry_db_health.get_db_readonly", side_effect=_raises), \
             patch("scry.config.get_db_path", return_value=db), \
             patch("scry.config.get_project_root", return_value=tmp_path), \
             patch("scry.tools._staleness.get_heartbeat_path", return_value=hb):
            result = json.loads(_run(scry_db_health()))

        # Corrupt takes priority; stale is an advisory on a healthy DB.
        assert result["status"] == "corrupt"


# ---------------------------------------------------------------------------
# scry_sql / scry_grep: stale warning propagation
# ---------------------------------------------------------------------------

class TestQueryToolsStaleWarning:
    """scry_sql and scry_grep add _scry_index_warning when watcher is stale."""

    def _run_scry_sql(self, query: str, hb_path: Path | None) -> dict:
        from scry.tools.scry_sql import scry_sql
        import sqlite3
        from scry.service.migration import run_migrations
        from pathlib import Path as _P
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            db = _P(td) / "project.db"
            c = sqlite3.connect(str(db))
            c.row_factory = sqlite3.Row
            run_migrations(conn=c)
            c.close()

            def _fake_get_db_readonly():
                if db.exists():
                    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
                else:
                    conn = sqlite3.connect(str(db), timeout=30)
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.row_factory = sqlite3.Row
                return conn

            with patch("scry.tools.scry_sql.get_db_readonly", _fake_get_db_readonly), \
                 patch(
                     "scry.tools._staleness.get_heartbeat_path",
                     return_value=hb_path or _P(td) / "no_heartbeat",
                 ):
                return json.loads(_run(scry_sql(query)))

    def test_no_warning_when_watcher_ok(self, tmp_path):
        hb = tmp_path / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=5)
        result = self._run_scry_sql("SELECT 1 AS x", hb)
        assert "_scry_index_warning" not in result

    def test_no_warning_when_no_heartbeat(self, tmp_path):
        result = self._run_scry_sql("SELECT 1 AS x", None)
        assert "_scry_index_warning" not in result

    def test_warning_when_watcher_stale(self, tmp_path):
        hb = tmp_path / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=STALE_THRESHOLD_SECS + 60)
        result = self._run_scry_sql("SELECT 1 AS x", hb)
        assert "_scry_index_warning" in result
        assert "[scry-index-warning]" in result["_scry_index_warning"]

    def test_results_still_returned_when_stale(self, tmp_path):
        hb = tmp_path / "watcher_heartbeat"
        _write_heartbeat(hb, age_secs=STALE_THRESHOLD_SECS + 60)
        result = self._run_scry_sql("SELECT 1 AS x", hb)
        # Results should be present even with the warning.
        assert "results" in result
        assert "row_count" in result


# ---------------------------------------------------------------------------
# read_index_heartbeat
# ---------------------------------------------------------------------------

class TestReadIndexHeartbeat:
    def test_absent_file_returns_none(self, tmp_path):
        ihb = tmp_path / ".scry" / "runtime" / "index_heartbeat"
        with patch("scry.tools._staleness.get_index_heartbeat_path", return_value=ihb):
            indexed_at, age_secs = read_index_heartbeat(tmp_path)
        assert indexed_at is None
        assert age_secs is None

    def test_fresh_heartbeat_returns_small_age(self, tmp_path):
        ihb = tmp_path / ".scry" / "runtime" / "index_heartbeat"
        _write_index_heartbeat(ihb, age_secs=5)
        with patch("scry.tools._staleness.get_index_heartbeat_path", return_value=ihb):
            indexed_at, age_secs = read_index_heartbeat(tmp_path)
        assert indexed_at is not None
        assert age_secs is not None
        assert age_secs < 60

    def test_stale_heartbeat_returns_large_age(self, tmp_path):
        ihb = tmp_path / ".scry" / "runtime" / "index_heartbeat"
        _write_index_heartbeat(ihb, age_secs=INDEX_STALE_THRESHOLD_SECS + 120)
        with patch("scry.tools._staleness.get_index_heartbeat_path", return_value=ihb):
            _, age_secs = read_index_heartbeat(tmp_path)
        assert age_secs is not None
        assert age_secs >= INDEX_STALE_THRESHOLD_SECS


# ---------------------------------------------------------------------------
# index_status_fields
# ---------------------------------------------------------------------------

class TestIndexStatusFields:
    def test_absent(self, tmp_path):
        ihb = tmp_path / ".scry" / "runtime" / "index_heartbeat"
        with patch("scry.tools._staleness.get_index_heartbeat_path", return_value=ihb):
            fields = index_status_fields(tmp_path)
        assert fields["index_status"] == "absent"
        assert fields["index_alive_at"] is None
        assert fields["index_age_secs"] is None

    def test_ok(self, tmp_path):
        ihb = tmp_path / ".scry" / "runtime" / "index_heartbeat"
        _write_index_heartbeat(ihb, age_secs=10)
        with patch("scry.tools._staleness.get_index_heartbeat_path", return_value=ihb):
            fields = index_status_fields(tmp_path)
        assert fields["index_status"] == "ok"
        assert fields["index_alive_at"] is not None
        assert fields["index_age_secs"] < INDEX_STALE_THRESHOLD_SECS

    def test_stale(self, tmp_path):
        ihb = tmp_path / ".scry" / "runtime" / "index_heartbeat"
        _write_index_heartbeat(ihb, age_secs=INDEX_STALE_THRESHOLD_SECS + 120)
        with patch("scry.tools._staleness.get_index_heartbeat_path", return_value=ihb):
            fields = index_status_fields(tmp_path)
        assert fields["index_status"] == "stale"
        assert fields["index_age_secs"] >= INDEX_STALE_THRESHOLD_SECS


# ---------------------------------------------------------------------------
# scry_db_health: index stale sets overall status=stale
# ---------------------------------------------------------------------------

class TestScryDbHealthIndexStaleness:
    """When watcher is ok but index is stale, status should be stale."""

    def _call_health_full(
        self,
        db_path: Path,
        watcher_hb: Path | None,
        index_hb: Path | None,
    ) -> dict:
        import sqlite3
        from scry.service.migration import run_migrations
        from scry.tools.scry_db_health import scry_db_health

        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        run_migrations(conn=c)
        c.close()

        def _fake_get_db_readonly():
            if db_path.exists():
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
            else:
                conn = sqlite3.connect(str(db_path), timeout=30)
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.row_factory = sqlite3.Row
            return conn

        watcher_hb_path = watcher_hb or db_path.parent / "no_watcher_hb"
        index_hb_path = index_hb or db_path.parent / "no_index_hb"

        with patch("scry.tools.scry_db_health.get_db_readonly", _fake_get_db_readonly), \
             patch("scry.config.get_db_path", return_value=db_path), \
             patch("scry.config.get_project_root", return_value=db_path.parent), \
             patch("scry.tools._staleness.get_heartbeat_path", return_value=watcher_hb_path), \
             patch("scry.tools._staleness.get_index_heartbeat_path", return_value=index_hb_path):
            return json.loads(_run(scry_db_health()))

    def test_ok_watcher_stale_index_sets_status_stale(self, tmp_path):
        """watcher fresh + index stale → status=stale."""
        db = tmp_path / "project.db"
        watcher_hb = tmp_path / "watcher_heartbeat"
        index_hb = tmp_path / "index_heartbeat"
        _write_heartbeat(watcher_hb, age_secs=10)  # fresh watcher
        _write_index_heartbeat(index_hb, age_secs=INDEX_STALE_THRESHOLD_SECS + 120)

        result = self._call_health_full(db, watcher_hb, index_hb)

        assert result["status"] == "stale"
        assert result["index_status"] == "stale"
        assert result["watcher_status"] == "ok"
        assert "write path" in result["error"] or "stalled" in result["error"]

    def test_ok_watcher_ok_index_no_stale(self, tmp_path):
        """Both fresh → status=ok."""
        db = tmp_path / "project.db"
        watcher_hb = tmp_path / "watcher_heartbeat"
        index_hb = tmp_path / "index_heartbeat"
        _write_heartbeat(watcher_hb, age_secs=10)
        _write_index_heartbeat(index_hb, age_secs=10)

        result = self._call_health_full(db, watcher_hb, index_hb)

        assert result["status"] == "ok"
        assert result["index_status"] == "ok"
        assert result["watcher_status"] == "ok"

    def test_absent_index_no_stale(self, tmp_path):
        """Missing index_heartbeat (normal at startup) does not set stale."""
        db = tmp_path / "project.db"
        watcher_hb = tmp_path / "watcher_heartbeat"
        _write_heartbeat(watcher_hb, age_secs=10)

        result = self._call_health_full(db, watcher_hb, None)

        # absent index is NOT an error — daemon may just not have indexed yet
        assert result["index_status"] == "absent"
        assert result["status"] == "ok"

    def test_index_fields_present_in_all_responses(self, tmp_path):
        """index_alive_at, index_age_secs, index_status must always be present."""
        db = tmp_path / "project.db"
        result = self._call_health_full(db, None, None)
        assert "index_alive_at" in result
        assert "index_age_secs" in result
        assert "index_status" in result
