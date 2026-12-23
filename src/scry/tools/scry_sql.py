"""scry_sql MCP tool — read-only SQL gateway."""
from __future__ import annotations

from scry.config import get_db_readonly
from scry.service.query import run_query
from scry.tools._common import serialize
from scry.tools._staleness import (
    STALE_THRESHOLD_SECS,
    build_stale_warning,
    read_watcher_heartbeat,
)


async def scry_sql(query: str) -> str:
    """Execute a read-only SQL query against the scry project database.
    Use this to discover project state, search docs, check coverage, inspect anchors.

    Supports SELECT and WITH (CTE) queries only. All mutator keywords
    (INSERT, UPDATE, DELETE, DROP, etc.) are blocked.

    Key tables:
      scry__doc        — knowledge graph entries (@scry.entry markers)
                         columns: id, kind, status, weight, summary, rationale, applies,
                                  current_path, ephemeral, missing_since, content_hash,
                                  extras (JSON1; NULL when absent), created_at, updated_at
                         IMPORTANT: NO "tags" column. NO "seeded_questions" column.
                         Tags live in scry__doc_tag; seeded questions in
                         scry__doc_seeded_question. See join examples below.
                         extras: single-depth scalar map per scry-spec FR4.B (v1.1.0+).
                         Query with JSON1, e.g.
                           SELECT id, json_extract(extras, '$.cost_usd') AS cost
                           FROM scry__doc WHERE kind = 'deliverable' ORDER BY cost DESC
      scry__doc_tag    — tags as a join table: doc_id, tag
                         Filter by tag:
                           SELECT d.id, d.summary
                           FROM scry__doc d
                           JOIN scry__doc_tag t ON t.doc_id = d.id
                           WHERE t.tag = 'topic:auth'
                         List a doc's tags (group_concat):
                           SELECT d.id, group_concat(t.tag, ', ') AS tags
                           FROM scry__doc d
                           JOIN scry__doc_tag t ON t.doc_id = d.id
                           GROUP BY d.id
      scry__doc_seeded_question — seeded questions: doc_id, ordinal, question
      scry__anchor     — named code location bookmarks: id, doc_id, description,
                         content_hash, created_at, updated_at
      scry__anchor_seeded_question — anchor seeded questions: anchor_id, ordinal, question
      scry__bind       — binding markers (@scry.bind): id, source_doc_id, source_local_id,
                         target_id, target_fragment, comment, content_hash, created_at,
                         updated_at
      scry__rel        — typed edges between docs: from_id, to_id, predicate (depends_on|implements|supersedes|satisfies), fragment
      scry__file       — universal file body index: path, doc_id, body, content_hash,
                         last_modified
      scry__bind_fts   — full-text search over bindings (source_local_id, target_id, comment)
      scry__warning    — lint-style warnings: id, kind, marker_kind, marker_id, file_path,
                         message, detected_at (kinds: misplaced_doc, depends_on_cycle)
      scry__doc_fts    — full-text search over docs (id, summary, rationale, applies, current_path)
                         FTS example (join back to get full row):
                           SELECT d.id, d.summary
                           FROM scry__doc d
                           JOIN scry__doc_fts f ON f.id = d.id
                           WHERE scry__doc_fts MATCH 'auth login'
                         Or use LIKE on scry__doc columns for simpler substring search:
                           SELECT id, summary FROM scry__doc
                           WHERE summary LIKE '%auth%' ORDER BY weight DESC
      scry__doc_tag_fts — full-text search over tags (tag, doc_id UNINDEXED)
      scry__doc_seeded_question_fts — full-text search over seeded questions (question, doc_id UNINDEXED)
      scry__anchor_fts — full-text search over anchors (id, description)
      scry__file_fts   — full-text search over file bodies (path, body); prefer scry_grep tool

    Returns JSON: {"results": [...], "row_count": N}

    Results stop at 10,000 rows or 20 million characters of data. A result that
    was cut off also has "truncated": true and "truncated_reason", and row_count
    is then the number of rows returned, not the total. A query that runs longer
    than 30 s returns an "error".

    When the watcher heartbeat is stale (daemon alive but indexing stopped),
    a "_scry_index_warning" field is prepended to the response.  This does
    not affect "results" or "row_count" — it is an advisory only.
    """
    conn = get_db_readonly()
    try:
        result = run_query(conn, query)
    finally:
        conn.close()

    # Check watcher staleness — advisory only, never raises.
    try:
        _, age_secs = read_watcher_heartbeat()
        if age_secs is not None and age_secs >= STALE_THRESHOLD_SECS:
            result["_scry_index_warning"] = build_stale_warning(age_secs)
    except Exception:
        pass

    return serialize(result)
