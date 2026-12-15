"""Tests for scry_expand_query (W2 Tier A query expansion)."""
from __future__ import annotations

import json
import sqlite3

import pytest

from scry.service.migration import run_migrations
from scry.tools.scry_expand_query import (
    _extract_also_keywords,
    _stem,
    _tokenize,
    _expand_inner,
)


# ---------------------------------------------------------------------------
# Unit tests: tokenizer
# ---------------------------------------------------------------------------

def test_tokenize_basic():
    tokens = _tokenize("auth login session")
    assert "auth" in tokens
    assert "login" in tokens
    assert "session" in tokens


def test_tokenize_drops_stop_words():
    tokens = _tokenize("how to use the auth system")
    assert "how" not in tokens
    assert "the" not in tokens
    assert "to" not in tokens
    assert "auth" in tokens
    assert "system" in tokens


def test_tokenize_deduplicates():
    tokens = _tokenize("auth auth auth")
    assert tokens.count("auth") == 1


def test_tokenize_min_length():
    tokens = _tokenize("it is a auth")
    # single-char and two-char tokens below min-length 3 are dropped
    assert "it" not in tokens
    assert "is" not in tokens
    assert "a" not in tokens
    assert "auth" in tokens


# ---------------------------------------------------------------------------
# Unit tests: stemmer
# ---------------------------------------------------------------------------

def test_stem_ing():
    assert _stem("indexing") == "index"


def test_stem_ed():
    assert _stem("indexed") == "index"


def test_stem_er():
    assert _stem("watcher") == "watch"


def test_stem_ation():
    # "authentication" ends in "ation" (5 chars) → stem is "authentic" (9 chars)
    assert _stem("authentication") == "authentic"


def test_stem_no_match():
    assert _stem("auth") is None  # too short after stripping


def test_stem_ness():
    assert _stem("freshness") == "fresh"


# ---------------------------------------------------------------------------
# Unit tests: Also: extractor
# ---------------------------------------------------------------------------

def test_extract_also_keywords_basic():
    summary = "Some description. Also: auth, login, session token."
    keywords = _extract_also_keywords(summary)
    assert "auth" in keywords
    assert "login" in keywords
    assert "session" in keywords


def test_extract_also_keywords_no_also():
    summary = "No keyword cluster here."
    assert _extract_also_keywords(summary) == []


def test_extract_also_keywords_multiword_phrases():
    summary = "Desc. Also: overflow rescan loop, inotify kernel queue, WAL write flood."
    keywords = _extract_also_keywords(summary)
    assert "overflow" in keywords
    assert "rescan" in keywords
    assert "inotify" in keywords
    assert "kernel" in keywords


# ---------------------------------------------------------------------------
# Integration tests: _expand_inner against a real in-memory DB
# ---------------------------------------------------------------------------

@pytest.fixture
def populated_conn():
    """In-memory DB with a few docs, tags, and FTS entries."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)

    # Insert docs with Also: clusters in summaries
    docs = [
        ("lesson.auth-flow~abc12345", "lesson", "active", 0.9,
         "Auth flow implementation. Also: authentication, session, token, login credential."),
        ("lesson.watcher-thread~def67890", "lesson", "active", 0.8,
         "Watchdog thread explosion. Also: inotify, observer, thread count, watcher overflow."),
        ("design.scry-daemon~fed09876", "design", "active", 0.7,
         "Scry daemon architecture. Also: daemon, serve-daemon, PID, heartbeat, WAL."),
    ]
    for (doc_id, kind, status, weight, summary) in docs:
        conn.execute(
            "INSERT INTO scry__doc(id, kind, status, weight, summary, "
            "current_path, content_hash) VALUES (?,?,?,?,?,?,?)",
            (doc_id, kind, status, weight, summary,
             f"agent/lessons/{doc_id}.md", "deadbeef"),
        )

    # Insert tags
    tags = [
        ("lesson.auth-flow~abc12345", "topic:auth"),
        ("lesson.auth-flow~abc12345", "auth"),
        ("lesson.auth-flow~abc12345", "topic:session"),
        ("lesson.auth-flow~abc12345", "session"),
        ("lesson.watcher-thread~def67890", "topic:inotify"),
        ("lesson.watcher-thread~def67890", "inotify"),
        ("lesson.watcher-thread~def67890", "watcher"),
        ("design.scry-daemon~fed09876", "topic:daemon"),
        ("design.scry-daemon~fed09876", "daemon"),
    ]
    conn.executemany(
        "INSERT INTO scry__doc_tag(doc_id, tag) VALUES (?,?)", tags
    )

    # Rebuild FTS
    conn.execute("INSERT INTO scry__doc_fts(scry__doc_fts) VALUES ('rebuild')")
    conn.commit()
    yield conn
    conn.close()


def test_expand_inner_returns_original_first(populated_conn):
    result = _expand_inner(populated_conn, "auth login")
    assert result["original"] == "auth login"
    assert result["queries"][0] == "auth login"


def test_expand_inner_includes_key_terms(populated_conn):
    result = _expand_inner(populated_conn, "auth login")
    queries = result["queries"]
    assert "auth" in queries
    assert "login" in queries


def test_expand_inner_tag_expansion(populated_conn):
    result = _expand_inner(populated_conn, "auth login")
    queries = result["queries"]
    # "topic:auth" bare form "auth" is already in terms; "session" comes from tag
    assert "session" in queries


def test_expand_inner_also_expansion(populated_conn):
    result = _expand_inner(populated_conn, "auth login")
    queries = result["queries"]
    # "token" and "credential" come from the Also: cluster in lesson.auth-flow
    assert "token" in queries or "credential" in queries


def test_expand_inner_query_count_bounded(populated_conn):
    result = _expand_inner(populated_conn, "auth login session token daemon inotify watcher")
    assert len(result["queries"]) <= 15


def test_expand_inner_no_duplicates(populated_conn):
    result = _expand_inner(populated_conn, "auth login")
    seen = set()
    for q in result["queries"]:
        assert q not in seen, f"Duplicate: {q!r}"
        seen.add(q)


def test_expand_inner_empty_prompt(populated_conn):
    result = _expand_inner(populated_conn, "")
    assert result["queries"] == [""]


def test_expand_inner_all_stop_words(populated_conn):
    result = _expand_inner(populated_conn, "the in and or")
    # Tokenizer strips all stop words → empty terms → original only
    assert result["queries"] == ["the in and or"]


def test_expand_inner_stem_variants(populated_conn):
    # "indexing" → stem "index"; "index" should appear in queries
    result = _expand_inner(populated_conn, "indexing")
    assert "index" in result["queries"] or "indexing" in result["queries"]


# ---------------------------------------------------------------------------
# Async wrapper smoke test
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_scry_expand_query_returns_valid_json(monkeypatch, populated_conn):
    """scry_expand_query calls get_db_readonly(); monkeypatch to inject our conn."""
    import sys
    import importlib
    # Resolve the actual module object (not the same-named function in scry.tools)
    mod = sys.modules.get("scry.tools.scry_expand_query") or importlib.import_module(
        "scry.tools.scry_expand_query"
    )
    monkeypatch.setattr(mod, "get_db_readonly", lambda: populated_conn)

    from scry.tools.scry_expand_query import scry_expand_query
    raw = await scry_expand_query("auth login")
    data = json.loads(raw)
    assert "original" in data
    assert "queries" in data
    assert isinstance(data["queries"], list)
    assert len(data["queries"]) >= 1
