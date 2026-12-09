"""scry_sql — read-only SQL gateway."""
from __future__ import annotations

import re
import sqlite3
from typing import Any

_MUTATORS = (
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE",
    "REPLACE", "TRUNCATE", "ATTACH", "DETACH", "PRAGMA",
    "VACUUM", "REINDEX",
)

# Targeted hints for columns that don't exist on scry__doc but agents
# commonly query (because the @scry.entry YAML fields share those names).
_MISSING_COLUMN_HINTS: dict[str, str] = {
    "tags": (
        "scry__doc has no 'tags' column — tags live in the join table "
        "scry__doc_tag (columns: doc_id, tag). "
        "Filter by tag: SELECT d.id, d.summary FROM scry__doc d "
        "JOIN scry__doc_tag t ON t.doc_id = d.id WHERE t.tag = 'topic:auth'. "
        "List a doc's tags: SELECT d.id, group_concat(t.tag, ', ') AS tags "
        "FROM scry__doc d JOIN scry__doc_tag t ON t.doc_id = d.id "
        "GROUP BY d.id."
    ),
    "seeded_questions": (
        "scry__doc has no 'seeded_questions' column — seeded questions live "
        "in scry__doc_seeded_question (columns: doc_id, ordinal, question). "
        "Join example: SELECT d.id, q.question FROM scry__doc d "
        "JOIN scry__doc_seeded_question q ON q.doc_id = d.id."
    ),
}

_GENERIC_SCHEMA_HINT = (
    "Check the scry_sql tool description for the full schema. "
    "Common mistakes: 'tags' is not a column on scry__doc — "
    "use scry__doc_tag join table instead."
)


def _strip_sql(sql: str) -> str:
    """Remove block (/* */) and line (-- ...) comments, then collapse whitespace."""
    no_block = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    no_line = re.sub(r"--[^\n]*", " ", no_block)
    return " ".join(no_line.split())


def validate_query(query: str) -> str | None:
    """Return error string if the query is rejected, else None."""
    if not query or not query.strip():
        return "empty query"
    cleaned = _strip_sql(query).upper()
    for kw in _MUTATORS:
        if re.search(rf"\b{kw}\b", cleaned):
            return f"query rejected: contains mutator keyword `{kw}`"
    first = cleaned.lstrip().split(" ", 1)[0] if cleaned.strip() else ""
    if first not in {"SELECT", "WITH"}:
        return "query rejected: must start with SELECT or WITH"
    return None


def run_query(conn: sqlite3.Connection, query: str) -> dict[str, Any]:
    err = validate_query(query)
    if err:
        return {"error": err}
    try:
        cursor = conn.execute(query)
        rows = cursor.fetchall()
        columns = [d[0] for d in cursor.description] if cursor.description else []
        results = [dict(zip(columns, row)) for row in rows]
        return {"results": results, "row_count": len(results)}
    except sqlite3.OperationalError as exc:
        msg = str(exc)
        if "no such column" in msg:
            # Extract column name from "no such column: <name>" or
            # "table X has no column named <name>"
            col = ""
            if ": " in msg:
                col = msg.rsplit(": ", 1)[-1].strip()
            elif "named " in msg:
                col = msg.rsplit("named ", 1)[-1].strip()
            hint = _MISSING_COLUMN_HINTS.get(col, _GENERIC_SCHEMA_HINT)
            return {"error": f"{msg} — {hint}"}
        return {"error": msg}
