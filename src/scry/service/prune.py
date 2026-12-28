# @scry.entry
# id: code.scry-prune-docs~826f6f17
# kind: code
# status: active
# weight: 0.6
# tags: ["topic:scry", "scry", "topic:prune", "prune", "topic:sqlite", "sqlite"]
# summary: >
#   `scry prune-docs`: deletes the listed scry__doc rows that have no file
#   (current_path is NULL), with their tag, question, anchor, bind, edge and
#   full-text rows, 200 ids per transaction; --dry-run only counts. A row with
#   a file is kept even when listed. Also: prune-docs, file-less doc rows,
#   orphan rows, ids file, rows inserted outside scry, delete docs.
# rationale: >
#   surface --force deletes only rows whose file has gone; a row that never had
#   a file could be removed only by a full rebuild.
# applies: removing doc rows that have no file, changing what a doc delete removes
# seeded_questions:
#   - "How do I delete scry doc rows that have no file?"
#   - "scry prune-docs ids-file dry-run"
# @scry.entry.end
"""Delete listed scry__doc rows that have no file.

A normal walk never touches them: ``surface --force`` removes rows whose file
has gone, and these have no path at all.  Safe beside a live daemon and MCP
servers: one short transaction per batch.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Iterable

from scry.config import get_db, get_db_readonly

_BATCH = 200
_CHECKPOINT_EVERY_BATCHES = 20
#: Gap between batches, so a writer waiting on the lock gets it.
_PAUSE_S = 0.05


def read_ids_file(path: Path) -> list[str]:
    """One doc id per line; blank lines and repeats are dropped."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    return list(dict.fromkeys(s for s in (line.strip() for line in lines) if s))


def _marks(values: list[str]) -> str:
    return ",".join("?" * len(values))


def _fileless(conn: sqlite3.Connection, ids: list[str]) -> list[str]:
    rows = conn.execute(
        f"SELECT id FROM scry__doc WHERE current_path IS NULL AND id IN ({_marks(ids)})",
        ids,
    ).fetchall()
    return [r[0] for r in rows]


def _count(conn: sqlite3.Connection, ids: list[str]) -> tuple[int, int]:
    """(rows without a file, rows with one) among ``ids``."""
    row = conn.execute(
        "SELECT COALESCE(SUM(current_path IS NULL), 0), "
        "       COALESCE(SUM(current_path IS NOT NULL), 0) "
        f"FROM scry__doc WHERE id IN ({_marks(ids)})",
        ids,
    ).fetchone()
    return row[0], row[1]


def _delete(conn: sqlite3.Connection, ids: list[str]) -> None:
    """Remove the docs and what their foreign keys declare they own.

    The connection leaves ``foreign_keys`` off, so nothing cascades by itself.
    The content-table FTS indexes follow their tables by trigger; the tag and
    question indexes are filled by hand and emptied by hand.
    """
    q = _marks(ids)
    conn.execute(
        "DELETE FROM scry__anchor_seeded_question WHERE anchor_id IN "
        f"(SELECT id FROM scry__anchor WHERE doc_id IN ({q}))",
        ids,
    )
    for table, column in (
        ("scry__anchor", "doc_id"),
        ("scry__bind", "source_doc_id"),
        ("scry__rel", "from_id"),
        ("scry__doc_tag", "doc_id"),
        ("scry__doc_tag_fts", "doc_id"),
        ("scry__doc_seeded_question", "doc_id"),
        ("scry__doc_seeded_question_fts", "doc_id"),
    ):
        conn.execute(f"DELETE FROM {table} WHERE {column} IN ({q})", ids)
    conn.execute(f"UPDATE scry__file SET doc_id = NULL WHERE doc_id IN ({q})", ids)
    conn.execute(f"DELETE FROM scry__doc WHERE id IN ({q})", ids)


def prune_docs(db_path: Path, ids: Iterable[str], *, dry_run: bool = False) -> dict:
    """Delete the rows among ``ids`` whose ``current_path`` is NULL.

    Returns counts: ``listed``, ``deleted`` (``would_delete`` on a dry run),
    ``kept_with_file`` and ``not_found``.  A batch that fails raises; the
    batches before it stay deleted, and running again finishes the job.
    """
    ids = list(ids)
    batches = [ids[i:i + _BATCH] for i in range(0, len(ids), _BATCH)]
    removed = kept = 0
    conn = get_db_readonly(db_path) if dry_run else get_db(db_path)
    try:
        conn.isolation_level = None  # explicit BEGIN / COMMIT below
        for n, batch in enumerate(batches, start=1):
            if dry_run:
                fileless, with_file = _count(conn, batch)
                removed += fileless
                kept += with_file
                continue
            # IMMEDIATE: no writer can give a row a file between check and delete.
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, with_file = _count(conn, batch)
                targets = _fileless(conn, batch)
                if targets:
                    _delete(conn, targets)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            removed += len(targets)
            kept += with_file
            if n % _CHECKPOINT_EVERY_BATCHES == 0:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            time.sleep(_PAUSE_S)
    finally:
        conn.close()
    return {
        "database": str(db_path),
        "dry_run": dry_run,
        "listed": len(ids),
        "would_delete" if dry_run else "deleted": removed,
        "kept_with_file": kept,
        "not_found": len(ids) - removed - kept,
    }
