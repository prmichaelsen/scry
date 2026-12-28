"""scry_sql tests (FR15, FR16)."""
from __future__ import annotations

from scry.service import query as query_module
from scry.service.query import _strip_string_literals, run_query, validate_query


def test_select_passes():
    assert validate_query("SELECT 1") is None
    assert validate_query("WITH x AS (SELECT 1) SELECT * FROM x") is None


def test_mutators_rejected():
    for q in (
        "DELETE FROM scry__doc",
        "INSERT INTO scry__doc VALUES (1)",
        "UPDATE scry__doc SET id=1",
        "DROP TABLE x",
        "CREATE TABLE x (id INT)",
        "PRAGMA foreign_keys=ON",
        "ALTER TABLE x ADD COLUMN y",
    ):
        assert validate_query(q) is not None, f"should reject: {q}"


def test_comments_dont_smuggle_mutators():
    # Inline comment containing DELETE — should still pass when the actual statement is SELECT.
    assert validate_query("SELECT 1 -- DELETE FROM x") is None
    # Block comment hiding a mutator with a SELECT prefix shouldn't open a DELETE.
    assert validate_query("SELECT /* DELETE FROM x */ 1") is None


def test_run_query_returns_results(conn):
    out = run_query(conn, "SELECT 1 AS x, 'hi' AS y")
    assert out["row_count"] == 1
    assert out["results"][0]["x"] == 1
    assert out["results"][0]["y"] == "hi"


def test_run_query_blocks_mutator(conn):
    out = run_query(conn, "DELETE FROM scry__doc")
    assert "error" in out


def test_empty_query_rejected():
    assert validate_query("") is not None
    assert validate_query("   ") is not None


def test_no_such_column_tags_returns_hint(conn):
    """Querying a 'tags' column on scry__doc returns a hint pointing to scry__doc_tag."""
    out = run_query(conn, "SELECT id, tags FROM scry__doc")
    assert "error" in out
    assert "scry__doc_tag" in out["error"]
    assert "join" in out["error"].lower()


def test_no_such_column_seeded_questions_returns_hint(conn):
    """Querying a 'seeded_questions' column returns a hint pointing to scry__doc_seeded_question."""
    out = run_query(conn, "SELECT id, seeded_questions FROM scry__doc")
    assert "error" in out
    assert "scry__doc_seeded_question" in out["error"]


def test_no_such_column_generic_returns_hint(conn):
    """Unknown missing columns return a generic schema hint."""
    out = run_query(conn, "SELECT id, nonexistent_col FROM scry__doc")
    assert "error" in out
    assert "no such column" in out["error"]
    # Generic hint points to the schema
    assert "scry__doc_tag" in out["error"] or "schema" in out["error"].lower()


# ---------------------------------------------------------------------------
# String-literal stripping (FR: mutator keywords in quoted values pass)
# ---------------------------------------------------------------------------

class TestStripStringLiterals:
    def test_no_literals(self):
        assert _strip_string_literals("SELECT 1") == "SELECT 1"

    def test_simple_literal_replaced_with_space(self):
        result = _strip_string_literals("'hello'")
        assert result.strip() == ""

    def test_literal_with_mutator_keyword_removed(self):
        # The word REINDEX inside a string literal must be stripped.
        sql = "WHERE summary LIKE '%reindex%'"
        result = _strip_string_literals(sql)
        assert "REINDEX" not in result.upper()
        assert "reindex" not in result.lower()

    def test_escaped_single_quote_inside_literal(self):
        # '' inside a string is an escaped quote — stay inside the literal.
        sql = "WHERE name = 'it''s alive'"
        result = _strip_string_literals(sql)
        assert "alive" not in result
        assert "WHERE name =" in result

    def test_multiple_literals(self):
        sql = "WHERE a = 'update' OR b = 'delete'"
        result = _strip_string_literals(sql)
        assert "update" not in result
        assert "delete" not in result
        assert "WHERE a =" in result

    def test_unclosed_literal_consumes_rest(self):
        # Malformed SQL — unclosed string is treated as a literal to the end.
        sql = "SELECT 'unclosed"
        result = _strip_string_literals(sql)
        assert "unclosed" not in result
        assert "SELECT" in result


class TestValidateQueryStringLiterals:
    """validate_query must NOT reject queries whose literals happen to contain
    mutator keywords."""

    def test_like_reindex_passes(self):
        q = "SELECT id FROM scry__doc WHERE summary LIKE '%reindex%'"
        assert validate_query(q) is None

    def test_like_update_passes(self):
        q = "SELECT id FROM scry__doc WHERE summary LIKE '%update%'"
        assert validate_query(q) is None

    def test_like_delete_passes(self):
        q = "SELECT id FROM scry__doc WHERE id LIKE '%delete%'"
        assert validate_query(q) is None

    def test_like_create_passes(self):
        q = "SELECT id FROM scry__doc WHERE summary LIKE '%create table%'"
        assert validate_query(q) is None

    def test_real_mutator_still_rejected(self):
        # A real REINDEX statement (not inside a string) must still be rejected.
        assert validate_query("REINDEX scry__doc_fts") is not None

    def test_real_delete_still_rejected(self):
        assert validate_query("DELETE FROM scry__doc") is not None

    def test_mutator_in_comment_still_passes(self):
        # Existing test: comment hiding a mutator should pass (SELECT is real).
        assert validate_query("SELECT 1 -- DELETE FROM x") is None

    def test_escaped_quote_literal_with_keyword_passes(self):
        # Keyword inside a string with an escaped quote must still pass.
        q = "SELECT id FROM scry__doc WHERE summary LIKE '%it''s a create%'"
        assert validate_query(q) is None


# ---------------------------------------------------------------------------
# Result and run-time limits
# ---------------------------------------------------------------------------

_COUNT = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n{where}) "
_ENDLESS = _COUNT.format(where="")


def test_row_limit_reports_cut_off(conn, monkeypatch):
    monkeypatch.setattr(query_module, "MAX_ROWS", 5)
    out = run_query(conn, _ENDLESS + "SELECT i FROM n")
    assert [r["i"] for r in out["results"]] == [1, 2, 3, 4, 5]
    assert out["row_count"] == 5
    assert out["truncated"] is True
    assert "5 rows" in out["truncated_reason"]


def test_result_of_exactly_the_row_limit_is_not_truncated(conn, monkeypatch):
    monkeypatch.setattr(query_module, "MAX_ROWS", 5)
    out = run_query(conn, _COUNT.format(where=" WHERE i < 5") + "SELECT i FROM n")
    assert out["row_count"] == 5
    assert "truncated" not in out


def test_size_limit_reports_cut_off(conn, monkeypatch):
    monkeypatch.setattr(query_module, "MAX_RESULT_CHARS", 250)
    out = run_query(conn, _ENDLESS + "SELECT printf('%100d', i) AS body FROM n")
    assert out["row_count"] == 2
    assert out["truncated"] is True
    assert "250 characters" in out["truncated_reason"]


def test_time_limit_stops_query_and_connection_stays_usable(conn, monkeypatch):
    monkeypatch.setattr(query_module, "MAX_SECONDS", 0.05)
    # The aggregate never yields a row, so only the time limit can stop it.
    out = run_query(conn, _ENDLESS + "SELECT count(*) AS c FROM n")
    assert "time limit" in out["error"]
    # The handler must be gone: a long query run directly now completes.
    rows = conn.execute(
        _COUNT.format(where=" WHERE i < 500000") + "SELECT count(*) FROM n"
    ).fetchall()
    assert rows[0][0] == 500000
