"""scry_expand_query MCP tool — deterministic query expansion.

W2 Tier A of the scry-in-agent-sessions design
(design.scry-in-agent-sessions~96ff7707).  Pure SQLite, no network, no
LLM calls.  Target latency: < 50 ms.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any

from scry.config import get_db_readonly
from scry.tools._common import serialize


# ------------------------------------------------------------------
# Stop words — minimal set for English technical prose
# ------------------------------------------------------------------
_STOP_WORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "by", "can",
    "do", "does", "for", "from", "has", "have", "how", "i", "in",
    "is", "it", "its", "my", "of", "on", "or", "so", "the", "that",
    "this", "these", "those", "to", "use", "using", "was", "we",
    "what", "when", "where", "which", "who", "why", "will", "with",
    "not", "no", "new", "get", "set", "add", "run", "make", "work",
    "also", "see", "note", "then", "than", "if", "else", "each",
    "any", "all", "own", "out", "up", "per", "may", "just", "one",
    "two", "their", "they",
})

# Common English suffixes to strip, longest first so "ation" beats "tion"
_SUFFIXES: tuple[str, ...] = (
    "ation", "ment", "ness", "ting", "ing", "tion", "ised", "ized",
    "ed", "er", "ly",
)

# Maximum terms to query the DB for (keeps total SQL calls bounded)
_MAX_TERMS_FOR_DB = 8

# Maximum docs to mine for Also: keywords
_MAX_ALSO_DOCS = 5

# Target output range
_MIN_QUERIES = 5
_MAX_QUERIES = 15


def _tokenize(text: str) -> list[str]:
    """Lowercase, split on non-alphanumerics, drop stop words, deduplicate.

    Minimum token length 3; keeps hyphens/underscores inside tokens.
    """
    tokens = re.findall(r"[a-z][a-z0-9_-]*", text.lower())
    seen: set[str] = set()
    result: list[str] = []
    for t in tokens:
        if len(t) >= 3 and t not in _STOP_WORDS and t not in seen:
            seen.add(t)
            result.append(t)
    return result


def _stem(word: str) -> str | None:
    """Strip the longest matching common suffix; return stem or None.

    Minimum stem length 3.  Returns None when no suffix matches or
    stripping would leave a stub shorter than 3 characters.
    """
    for suffix in _SUFFIXES:
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            stem = word[: -len(suffix)]
            if len(stem) >= 3:
                return stem
    return None


def _extract_also_keywords(summary: str) -> list[str]:
    """Extract the keyword cluster after 'Also:' in a summary.

    The convention in scry marker summaries is a trailing
    "Also: term1, term2, term3" cluster.  This extracts those terms,
    tokenizes each one, and returns the unique non-stop-word tokens.
    """
    m = re.search(r"\bAlso:\s*(.+?)(?:\.\s*$|$)", summary, re.IGNORECASE | re.DOTALL)
    if not m:
        return []
    phrases = re.split(r",\s*", m.group(1).strip())
    result: list[str] = []
    seen: set[str] = set()
    for phrase in phrases:
        for tok in _tokenize(phrase):
            if tok not in seen:
                seen.add(tok)
                result.append(tok)
    return result


def _safe_fts_query(terms: list[str]) -> str:
    """Build a FTS5-safe MATCH query from a list of terms.

    Quotes each term so special characters don't break FTS5 syntax.
    Returns at most 4 terms joined by space (implicit AND).
    """
    safe = []
    for t in terms[:4]:
        # Escape double-quotes inside the term, then wrap in double-quotes
        safe.append('"' + t.replace('"', '""') + '"')
    return " ".join(safe)


def _expand_inner(conn: sqlite3.Connection, prompt: str) -> dict[str, Any]:
    terms = _tokenize(prompt)
    if not terms:
        return {"original": prompt, "queries": [prompt]}

    # Collect stems; skip if identical to an existing term
    stems: list[str] = []
    for t in terms:
        s = _stem(t)
        if s and s not in terms and s not in stems:
            stems.append(s)

    all_query_terms = terms + stems

    # --- 1. Tag adjacency expansion ---
    tag_tokens: list[str] = []
    for term in all_query_terms[:_MAX_TERMS_FOR_DB]:
        try:
            rows = conn.execute(
                "SELECT DISTINCT tag FROM scry__doc_tag "
                "WHERE tag LIKE ? ORDER BY tag LIMIT 20",
                (f"%{term}%",),
            ).fetchall()
        except sqlite3.Error:
            continue
        for (tag,) in rows:
            # Strip classifier prefix: "topic:auth" → "auth"
            bare = tag.split(":", 1)[-1]
            for tok in _tokenize(bare):
                if tok not in all_query_terms:
                    tag_tokens.append(tok)

    # --- 2. Also: keyword expansion ---
    also_tokens: list[str] = []
    if terms:
        fts_q = _safe_fts_query(terms)
        try:
            rows = conn.execute(
                "SELECT d.summary FROM scry__doc d "
                "JOIN scry__doc_fts f ON f.id = d.id "
                "WHERE scry__doc_fts MATCH ? "
                "ORDER BY d.weight DESC LIMIT ?",
                (fts_q, _MAX_ALSO_DOCS),
            ).fetchall()
            for (summary,) in rows:
                also_tokens.extend(_extract_also_keywords(summary))
        except sqlite3.Error:
            pass

    # --- 3. Assemble query list ---
    seen: set[str] = {prompt}
    queries: list[str] = [prompt]

    def _add(candidate: str) -> None:
        """Add candidate to queries if not already present."""
        if candidate and candidate not in seen and len(candidate.strip()) >= 2:
            seen.add(candidate)
            queries.append(candidate)

    # Individual terms (original first, then stems)
    for t in terms:
        _add(t)
    for t in stems:
        _add(t)

    # Tag-derived tokens (deduplicated)
    tag_seen: set[str] = set()
    for t in tag_tokens:
        if t not in tag_seen:
            tag_seen.add(t)
            _add(t)

    # Also: tokens
    also_seen: set[str] = set()
    for t in also_tokens:
        if t not in also_seen:
            also_seen.add(t)
            _add(t)

    # Combined variants: original terms paired with top also-tokens
    if len(terms) >= 2 and also_tokens:
        combined_base = " ".join(terms[:2])
        for at in also_tokens[:4]:
            _add(f"{combined_base} {at}")

    # Trim to target range
    if len(queries) > _MAX_QUERIES:
        queries = queries[:_MAX_QUERIES]

    return {"original": prompt, "queries": queries}


async def scry_expand_query(prompt: str) -> str:
    """Expand a search prompt into 5–15 query variants using the
    project knowledge graph.

    Variants are derived from three sources — all SQLite, < 50 ms,
    no network, no LLM calls:

    1. **Tag adjacency** — tags in scry__doc_tag that contain each
       key term, stripped of their classifier prefix (e.g.
       ``"topic:auth"`` → ``"auth"``).
    2. **Also: clusters** — keyword phrases from the ``"Also:"``
       sections at the end of top matching doc summaries.
    3. **Stem variants** — common English suffixes stripped (e.g.
       ``"indexing"`` → ``"index"``).

    Returns JSON::

        {
          "original": "<prompt as given>",
          "queries": ["<prompt>", "<term1>", "<term2>", ...]
        }

    Use the returned list as a ready-made multi-query plan for
    scry_sql or scry_grep.  Running the full list gives broader
    recall than any single query.

    Example::

        scry_expand_query("auth login")
        # → {"original": "auth login",
        #    "queries": ["auth login", "auth", "login",
        #                "authentication", "session", "token", ...]}
    """
    conn = get_db_readonly()
    try:
        result = _expand_inner(conn, prompt)
    finally:
        conn.close()
    return serialize(result)
