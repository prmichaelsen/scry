"""scry repair service — FTS rebuild for corrupt/out-of-sync FTS tables."""
from __future__ import annotations

import sqlite3
from typing import Any

from scry.config import get_db


# External-content FTS5 tables — rebuilt with FTS5 'rebuild' command.
# source content tables are authoritative; FTS index is derived.
_EXTERNAL_FTS = [
    "scry__doc_fts",
    "scry__anchor_fts",
    "scry__bind_fts",
    "scry__file_fts",
]

# Standalone FTS5 tables (not content-backed) — repopulated from source.
# Each entry: (fts_table, source_table, [columns_to_copy])
_STANDALONE_FTS: list[tuple[str, str, list[str]]] = [
    (
        "scry__doc_tag_fts",
        "scry__doc_tag",
        ["tag", "doc_id"],
    ),
    (
        "scry__doc_seeded_question_fts",
        "scry__doc_seeded_question",
        ["question", "doc_id"],
    ),
]


def repair_fts(
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Rebuild all FTS tables from their source content tables.

    Precondition: runs PRAGMA integrity_check first. Returns ok=False
    with an error if the main tables are corrupt — use
    ``scry surface --rebuild`` in that case.

    Returns a dict with:

      ok       bool — True if all FTS tables rebuilt successfully.
      error    str or None — explanation when ok=False.
      rebuilt  list[str] — table names that were rebuilt.
    """
    close_conn = conn is None
    if conn is None:
        conn = get_db()

    result: dict[str, Any] = {
        "ok": False,
        "error": None,
        "rebuilt": [],
    }

    try:
        # 1. Verify main tables are intact before attempting repair.
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.OperationalError as exc:
            result["error"] = (
                f"integrity_check failed: {exc} — "
                "cannot repair FTS without intact main tables"
            )
            return result

        if row is None:
            result["error"] = (
                "PRAGMA integrity_check returned no row — "
                "cannot repair FTS without intact main tables"
            )
            return result

        if row[0] != "ok":
            result["error"] = (
                f"integrity_check: {row[0]} — "
                "repair requires intact main tables; "
                "run `scry surface --rebuild` to restore the whole database"
            )
            return result

        # 2. Rebuild external-content FTS tables.
        for table in _EXTERNAL_FTS:
            try:
                conn.execute(f"INSERT INTO {table}({table}) VALUES ('rebuild')")
                conn.commit()
                result["rebuilt"].append(table)
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "no such table" in msg:
                    # Table absent — fresh/unmigrated DB; skip silently.
                    continue
                result["error"] = f"rebuilding {table}: {exc}"
                return result

        # 3. Repopulate standalone FTS tables (DELETE + re-INSERT).
        for fts_table, source_table, columns in _STANDALONE_FTS:
            col_list = ", ".join(columns)
            try:
                conn.execute(f"DELETE FROM {fts_table}")
                conn.execute(
                    f"INSERT INTO {fts_table}({col_list}) "
                    f"SELECT {col_list} FROM {source_table}"
                )
                conn.commit()
                result["rebuilt"].append(fts_table)
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "no such table" in msg:
                    continue
                result["error"] = f"repopulating {fts_table}: {exc}"
                return result

        result["ok"] = True
    finally:
        if close_conn:
            try:
                conn.close()
            except Exception:
                pass

    return result
