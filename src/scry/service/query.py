"""scry_sql — read-only SQL gateway."""
from __future__ import annotations

import re
import sqlite3
import time
from typing import Any

# Limits on one query, so a bad join cannot exhaust memory or hang the server.
MAX_ROWS = 10_000
MAX_RESULT_CHARS = 20_000_000  # total size of text and blob values
MAX_SECONDS = 30.0
_PROGRESS_STEPS = 10_000  # SQLite VM instructions between deadline checks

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


def _strip_string_literals(sql: str) -> str:
    """Remove single-quoted SQL string literals, handling '' escape sequences.

    Prevents mutator keywords embedded in quoted values (e.g.
    ``WHERE summary LIKE '%reindex%'``) from tripping the mutator check.
    Each literal is replaced with a single space so word boundaries are
    preserved.  Unclosed literals (malformed SQL) consume the rest of the
    string — the mutator check will then run on whatever precedes the
    opening quote, which is safe.
    """
    result: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        if sql[i] == "'":
            # Consume the opening quote and everything inside the literal.
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2  # escaped '' — skip both, stay inside
                    else:
                        i += 1  # closing quote — exit literal
                        break
                else:
                    i += 1
            result.append(" ")  # replace the whole literal with a space
        else:
            result.append(sql[i])
            i += 1
    return "".join(result)


def validate_query(query: str) -> str | None:
    """Return error string if the query is rejected, else None."""
    if not query or not query.strip():
        return "empty query"
    # Strip comments first, then string literals so that keywords embedded
    # in quoted values (e.g. WHERE summary LIKE '%reindex%') do not trigger
    # the mutator check.
    cleaned = _strip_sql(query)
    cleaned_no_literals = _strip_string_literals(cleaned)
    cleaned_upper = cleaned_no_literals.upper()
    for kw in _MUTATORS:
        if re.search(rf"\b{kw}\b", cleaned_upper):
            return f"query rejected: contains mutator keyword `{kw}`"
    first = cleaned_upper.lstrip().split(" ", 1)[0] if cleaned_upper.strip() else ""
    if first not in {"SELECT", "WITH"}:
        return "query rejected: must start with SELECT or WITH"
    return None


def run_query(conn: sqlite3.Connection, query: str) -> dict[str, Any]:
    err = validate_query(query)
    if err:
        return {"error": err}
    deadline = time.monotonic() + MAX_SECONDS
    timed_out = False

    def check_deadline() -> bool:
        nonlocal timed_out
        timed_out = time.monotonic() >= deadline
        return timed_out  # True makes SQLite interrupt the query

    conn.set_progress_handler(check_deadline, _PROGRESS_STEPS)
    cursor = None
    try:
        cursor = conn.execute(query)
        columns = [d[0] for d in cursor.description] if cursor.description else []
        results: list[dict[str, Any]] = []
        size = 0
        cut_off = ""
        # Fetch one row at a time so rows past a limit are never held.
        for row in cursor:
            if len(results) >= MAX_ROWS:
                cut_off = f"{MAX_ROWS} rows"
                break
            size += sum(len(v) for v in row if isinstance(v, (str, bytes)))
            if size > MAX_RESULT_CHARS:
                cut_off = f"{MAX_RESULT_CHARS} characters of data"
                break
            results.append(dict(zip(columns, row)))
        out: dict[str, Any] = {"results": results, "row_count": len(results)}
        if cut_off:
            out["truncated"] = True
            out["truncated_reason"] = (
                f"result cut off at the limit of {cut_off}; more rows exist. "
                "Check the join conditions, select fewer columns, aggregate, "
                "or page with ORDER BY and LIMIT/OFFSET."
            )
        return out
    except sqlite3.OperationalError as exc:
        if timed_out:
            return {
                "error": (
                    f"query stopped after the {MAX_SECONDS:g} s time limit. "
                    "Check for a join with a missing condition, or narrow the query."
                )
            }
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
    finally:
        if cursor is not None:
            cursor.close()
        conn.set_progress_handler(None, 0)
