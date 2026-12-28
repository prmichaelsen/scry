"""A caller that has not loaded scry_sql's description is still told the
argument's name and scry__doc's columns: by the server instructions and by
the "no such column" error.

The MCP client defers tool schemas, so a session can call scry_sql knowing
only those two texts.
"""
from __future__ import annotations

import re

import pytest

from scry.server import _build_instructions
from scry.service.query import SCRY_SQL_INTERFACE, run_query

MARKER_MODES = ("inline", "sidecar")
PATH_NAMES = (
    "path", "file_path", "filepath", "source_path", "source_file",
    "file", "filename",
)


def _table_columns(conn) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(scry__doc)")}


def _listed_columns(text: str) -> list[str]:
    """The names in the text's 'scry__doc columns: a, b, c.' sentence."""
    found = re.search(r"scry__doc columns: ([a-z_, ]+)\.", text)
    assert found, f"no column list in: {text}"
    return found.group(1).split(", ")


# 1. The instructions state the argument and the columns.

@pytest.mark.parametrize("mode", MARKER_MODES)
def test_instructions_name_the_argument_and_the_path_column(mode):
    text = _build_instructions(mode)
    assert "scry_sql takes one argument named `query`" in text
    assert "current_path is the file's path" in text
    assert "current_path" in _listed_columns(text)


@pytest.mark.parametrize("mode", MARKER_MODES)
def test_the_added_instructions_are_short(mode):
    assert SCRY_SQL_INTERFACE in _build_instructions(mode)
    assert len(SCRY_SQL_INTERFACE) <= 500


def test_off_mode_does_not_name_scry_sql():
    assert "scry_sql" not in _build_instructions("off")


# 2. A guessed path column is answered with the real one.

@pytest.mark.parametrize("name", PATH_NAMES)
def test_guessed_path_column_is_told_current_path(conn, name):
    error = run_query(conn, f"SELECT id, {name} FROM scry__doc")["error"]
    assert error.startswith(f"no such column: {name}")
    assert "scry__doc's path column is current_path" in error
    assert "scry__file has `path`" in error


@pytest.mark.parametrize("query", [
    "SELECT d.id, d.path FROM scry__doc d LIMIT 1",
    "SELECT id, file_path FROM scry__doc LIMIT 1",
])
def test_queries_forks_sent_are_told_current_path(conn, query):
    assert "current_path" in run_query(conn, query)["error"]


# 3. Every other missing column lists the columns.

@pytest.mark.parametrize("name", ["title", "d.title", "f.id"])
def test_other_missing_column_lists_the_columns(conn, name):
    query = f"SELECT {name} FROM scry__doc d"
    if name == "f.id":
        query = "SELECT f.id FROM scry__doc d"
    error = run_query(conn, query)["error"]
    assert "current_path" in _listed_columns(error)
    assert "scry__doc_tag" in error


# 4. An alias does not lose the hint.

@pytest.mark.parametrize("name", ["tags", "seeded_questions", "path", "title"])
def test_aliased_name_gets_the_bare_names_hint(conn, name):
    bare = run_query(conn, f"SELECT {name} FROM scry__doc d")["error"]
    aliased = run_query(conn, f"SELECT d.{name} FROM scry__doc d")["error"]
    assert aliased == bare.replace(
        f"no such column: {name}", f"no such column: d.{name}", 1
    )


def test_aliased_tags_query_a_fork_sent_gets_the_tags_hint(conn):
    query = "SELECT d.id FROM scry__doc d WHERE d.tags LIKE '%x%'"
    error = run_query(conn, query)["error"]
    assert "tags live in the join table scry__doc_tag" in error


# 5. Neither list can differ from the table.

@pytest.mark.parametrize("mode", MARKER_MODES)
def test_instruction_columns_match_the_table(conn, mode):
    listed = _listed_columns(_build_instructions(mode))
    assert len(listed) == len(set(listed))
    assert set(listed) == _table_columns(conn)


@pytest.mark.parametrize("name", ["title", "path"])
def test_error_columns_match_the_table(conn, name):
    error = run_query(conn, f"SELECT {name} FROM scry__doc")["error"]
    listed = _listed_columns(error)
    assert len(listed) == len(set(listed))
    assert set(listed) == _table_columns(conn)
