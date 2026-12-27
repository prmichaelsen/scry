"""A file whose @scry.entry id was replaced must not keep the old id's row.

Regression for the 2026-12-18 report: three files were written with a
``~PENDING`` placeholder id and ``status: draft``, then rewritten with a
minted id.  scry indexed the new id and left the old row live
(``missing_since`` NULL), so readers saw a draft doc that is in no file.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from scry.service.migration import run_migrations
from scry.service.surface import reindex_file, surface
from scry.service.sweep import sweep

OLD_ID = "code.replaced~PENDING"
NEW_ID = "code.replaced~cccccccc"
OTHER_ID = "code.sibling~dddddddd"


def _entry(scry_id: str, status: str = "draft", extra: str = "") -> str:
    return (
        f"# @scry.entry\n# id: {scry_id}\n# kind: code\n"
        f"# summary: replaced id test\n# status: {status}\n# weight: 0.1\n"
        f"# @scry.entry.end\n{extra}"
    )


def _project(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    project = tmp_path / "proj"
    project.mkdir()
    db_path = project / ".scry" / "data" / "project.db"
    db_path.parent.mkdir(parents=True)
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    run_migrations(conn=c)
    return project, c


def _live(c: sqlite3.Connection, path: str) -> list[str]:
    return sorted(
        r["id"]
        for r in c.execute(
            "SELECT id FROM scry__doc WHERE current_path = ? AND missing_since IS NULL",
            (path,),
        ).fetchall()
    )


def test_reindex_replaced_id_flags_old_row_missing(tmp_path: Path) -> None:
    project, c = _project(tmp_path)
    f = project / "m.py"
    f.write_text(_entry(OLD_ID), encoding="utf-8")
    reindex_file(c, f, project)
    assert _live(c, "m.py") == [OLD_ID]

    f.write_text(_entry(NEW_ID, "complete"), encoding="utf-8")
    reindex_file(c, f, project)

    assert _live(c, "m.py") == [NEW_ID]
    old = c.execute(
        "SELECT missing_since FROM scry__doc WHERE id = ?", (OLD_ID,)
    ).fetchone()
    assert old is not None and old["missing_since"] is not None
    c.close()


def test_reindex_keeps_every_id_still_in_file(tmp_path: Path) -> None:
    """A file that really holds several entries keeps all of them live."""
    project, c = _project(tmp_path)
    f = project / "m.py"
    f.write_text(_entry(OLD_ID) + _entry(OTHER_ID), encoding="utf-8")
    reindex_file(c, f, project)
    assert _live(c, "m.py") == sorted([OLD_ID, OTHER_ID])

    f.write_text(_entry(NEW_ID) + _entry(OTHER_ID), encoding="utf-8")
    reindex_file(c, f, project)
    assert _live(c, "m.py") == sorted([NEW_ID, OTHER_ID])
    c.close()


def test_reindex_file_with_marker_removed_flags_row_missing(tmp_path: Path) -> None:
    project, c = _project(tmp_path)
    f = project / "m.py"
    f.write_text(_entry(OLD_ID), encoding="utf-8")
    reindex_file(c, f, project)
    f.write_text("print('no marker now')\n", encoding="utf-8")
    reindex_file(c, f, project)
    assert _live(c, "m.py") == []
    c.close()


def test_replaced_id_edges_are_dropped(tmp_path: Path) -> None:
    project, c = _project(tmp_path)
    f = project / "m.py"
    f.write_text(_entry(OLD_ID).replace(
        "# @scry.entry.end", "# depends_on:\n#   - code.sibling~dddddddd\n# @scry.entry.end"
    ), encoding="utf-8")
    reindex_file(c, f, project)
    assert c.execute(
        "SELECT COUNT(*) FROM scry__rel WHERE from_id = ?", (OLD_ID,)
    ).fetchone()[0] == 1
    f.write_text(_entry(NEW_ID, "complete"), encoding="utf-8")
    reindex_file(c, f, project)
    assert c.execute(
        "SELECT COUNT(*) FROM scry__rel WHERE from_id = ?", (OLD_ID,)
    ).fetchone()[0] == 0
    c.close()


def test_surface_heals_replaced_id_left_by_older_scry(tmp_path: Path) -> None:
    """surface() flags a stale row whose path is on disk but whose id is not in it.

    Models a database written before the fix: both rows live at one path.
    """
    project, c = _project(tmp_path)
    f = project / "m.py"
    f.write_text(_entry(OLD_ID), encoding="utf-8")
    surface(c, project_root=project, force=False)
    f.write_text(_entry(NEW_ID, "complete"), encoding="utf-8")
    # Revive the old row as the unfixed indexer would have left it.
    reindex_file(c, f, project)
    c.execute("UPDATE scry__doc SET missing_since = NULL WHERE id = ?", (OLD_ID,))
    c.commit()
    assert _live(c, "m.py") == sorted([OLD_ID, NEW_ID])

    surface(c, project_root=project, force=False)
    assert _live(c, "m.py") == [NEW_ID]
    c.close()


def _bump(f: Path, seconds: int) -> None:
    os.utime(f, (time.time() + seconds, time.time() + seconds))


def test_sweep_does_not_revive_replaced_id(tmp_path: Path) -> None:
    project, c = _project(tmp_path)
    f = project / "tr" / "m.py"
    f.parent.mkdir()
    f.write_text(_entry(OLD_ID), encoding="utf-8")
    sweep(c, project, ["tr"])
    assert _live(c, "tr/m.py") == [OLD_ID]

    f.write_text(_entry(NEW_ID, "complete"), encoding="utf-8")
    _bump(f, 5)
    assert sweep(c, project, ["tr"])["healed"] == 0
    assert _live(c, "tr/m.py") == [NEW_ID]
    assert sweep(c, project, ["tr"])["healed"] == 0
    assert _live(c, "tr/m.py") == [NEW_ID]


def test_sweep_keeps_watcher_retirement_and_heals_id_in_file(tmp_path: Path) -> None:
    project, c = _project(tmp_path)
    f = project / "tr" / "m.py"
    f.parent.mkdir()
    f.write_text(_entry(OLD_ID), encoding="utf-8")
    reindex_file(c, f, project)
    f.write_text(_entry(NEW_ID, "complete"), encoding="utf-8")
    reindex_file(c, f, project)  # the watcher's path retires OLD_ID
    sweep(c, project, ["tr"])
    assert _live(c, "tr/m.py") == [NEW_ID]

    # A row flagged by mistake, whose id the file holds, still heals.
    c.execute("UPDATE scry__doc SET missing_since = 'x' WHERE id = ?", (NEW_ID,))
    c.commit()
    assert sweep(c, project, ["tr"])["healed"] == 1
    assert _live(c, "tr/m.py") == [NEW_ID]
