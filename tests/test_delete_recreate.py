"""Delete-then-recreate must not leave a doc flagged missing.

Regression for the 2026-12-17 report: a tool rewrote many tracked files
(delete, then recreate with the same content).  The watcher queued the
delete after the file was already back, and the later re-index of the
unchanged marker never cleared ``missing_since``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from scry.service.migration import run_migrations
from scry.service.surface import handle_file_deletion, reindex_file, surface
from scry.service.watcher import ScryWatcher

DOC_ID = "task.recreate~aaaaaaaa"
DEP_ID = "task.dependency~bbbbbbbb"


def _marker_text(scry_id: str, depends_on: str | None = None) -> str:
    dep = f"depends_on:\n  - {depends_on}\n" if depends_on else ""
    return (
        f"<!-- @scry.entry\nid: {scry_id}\nkind: task\n"
        f"summary: recreate test\nstatus: draft\nweight: 0.1\n{dep}"
        f"@scry.entry.end -->\n# body\n"
    )


def _project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    project.mkdir()
    db_path = project / ".scry" / "data" / "project.db"
    db_path.parent.mkdir(parents=True)
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    c.close()
    return project, db_path


def _row(db_path: Path, doc_id: str = DOC_ID):
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    try:
        return c.execute(
            "SELECT missing_since, current_path FROM scry__doc WHERE id = ?", (doc_id,)
        ).fetchone()
    finally:
        c.close()


def _rel_count(db_path: Path) -> int:
    c = sqlite3.connect(str(db_path))
    try:
        return c.execute(
            "SELECT COUNT(*) FROM scry__rel WHERE from_id = ? AND predicate = 'depends_on'",
            (DOC_ID,),
        ).fetchone()[0]
    finally:
        c.close()


def _conn(db_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    return c


def test_delete_event_after_recreate_does_not_flag_missing(tmp_path: Path) -> None:
    """A debounced delete that fires once the file is back must be dropped."""
    project, db_path = _project(tmp_path)
    f = project / "doc.md"
    text = _marker_text(DOC_ID, DEP_ID)
    f.write_text(text, encoding="utf-8")

    w = ScryWatcher(project_root=project, db_path=db_path, debounce_ms=10)
    try:
        w.start(run_cold_scan=False)
        w._enqueue_modify(str(f))
        w.flush()
        assert _row(db_path)["missing_since"] is None
        assert _rel_count(db_path) == 1

        # Delete then recreate with identical content, then the delete
        # event fires (debounce elapsed after the file was already back).
        f.unlink()
        f.write_text(text, encoding="utf-8")
        w._enqueue_delete(str(f))
        w.flush()
    finally:
        w.stop()

    row = _row(db_path)
    assert row["missing_since"] is None, "doc flagged missing while its file is on disk"
    assert row["current_path"] == "doc.md"
    assert _rel_count(db_path) == 1


def test_writer_drops_delete_when_file_exists(tmp_path: Path) -> None:
    """A delete already in the writer queue is re-checked at run time."""
    project, db_path = _project(tmp_path)
    f = project / "doc.md"
    f.write_text(_marker_text(DOC_ID, DEP_ID), encoding="utf-8")

    w = ScryWatcher(project_root=project, db_path=db_path, debounce_ms=10)
    try:
        w.start(run_cold_scan=False)
        w._enqueue_modify(str(f))
        w.flush()
        # The delete was queued while the file was absent; the file is back
        # by the time the writer runs it.
        w._write_queue.put((1, next(w._write_seq), ("delete", str(f))))
        w.flush()
    finally:
        w.stop()

    assert _row(db_path)["missing_since"] is None
    assert _rel_count(db_path) == 1


def test_real_delete_still_flags_missing(tmp_path: Path) -> None:
    """The guard must not suppress a genuine deletion."""
    project, db_path = _project(tmp_path)
    f = project / "doc.md"
    f.write_text(_marker_text(DOC_ID), encoding="utf-8")

    w = ScryWatcher(project_root=project, db_path=db_path, debounce_ms=10)
    try:
        w.start(run_cold_scan=False)
        w._enqueue_modify(str(f))
        w.flush()
        f.unlink()
        w._enqueue_delete(str(f))
        w.flush()
    finally:
        w.stop()

    assert _row(db_path)["missing_since"] is not None


def test_reindex_unchanged_file_clears_missing_flag_and_restores_rels(
    tmp_path: Path,
) -> None:
    """Re-indexing an unchanged marker must clear the flag and re-sync edges."""
    project, db_path = _project(tmp_path)
    f = project / "doc.md"
    f.write_text(_marker_text(DOC_ID, DEP_ID), encoding="utf-8")

    c = _conn(db_path)
    try:
        reindex_file(c, f, project)
        assert _rel_count(db_path) == 1
        # Deletion handler flags the doc and drops its edges.
        handle_file_deletion(c, "doc.md")
        assert _row(db_path)["missing_since"] is not None
        assert _rel_count(db_path) == 0
        # File is still on disk with identical content: re-index it.
        reindex_file(c, f, project)
    finally:
        c.close()

    assert _row(db_path)["missing_since"] is None
    assert _rel_count(db_path) == 1


def test_surface_heals_flagged_doc_whose_file_is_on_disk(tmp_path: Path) -> None:
    """A full surface() clears a stale flag when the file exists."""
    project, db_path = _project(tmp_path)
    f = project / "doc.md"
    f.write_text(_marker_text(DOC_ID, DEP_ID), encoding="utf-8")

    c = _conn(db_path)
    try:
        surface(c, project_root=project, force=False)
        handle_file_deletion(c, "doc.md")
        assert _row(db_path)["missing_since"] is not None
        surface(c, project_root=project, force=False)
    finally:
        c.close()

    assert _row(db_path)["missing_since"] is None
    assert _rel_count(db_path) == 1
