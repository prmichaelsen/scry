<!-- @scry.entry
id: internal.scry-expand-query-examples~4f212b10
kind: internal
status: active
weight: 0.8
tags:
  - "topic:scry-expand-query"
  - "scry-expand-query"
  - "topic:query-expansion"
  - "query-expansion"
  - "topic:agent-usage"
  - "agent-usage"
  - "scope:docs"
summary: >
  Usage guide and worked examples for scry_expand_query. The tool takes a
  text prompt and returns 5-15 expanded query variants derived from tag
  adjacency, Also: keyword clusters, and stem variants — all SQLite, no LLM,
  <50ms. scry_expand_query does NOT run searches; it returns a query list that
  the agent then passes to scry_sql or scry_grep. Two-step pattern: expand
  first, then scry_sql each returned query. Also: scry_expand_query, query
  expansion, agent calls, mcp__scry__scry_expand_query, scry_sql sequencing,
  multi-query plan, tag adjacency, also-keywords, stem variants, W2 Tier A.
rationale: >
  Originator asked for concrete examples after scry_expand_query shipped in
  v0.52.0. Documents the call signature, return shape, and the expand-then-
  query pattern so agents understand what to do with the returned list.
applies: >
  calling scry_expand_query for the first time, explaining what scry_expand_query
  returns, understanding whether scry_sql is needed after scry_expand_query,
  building multi-query search plans, diagnosing unexpected results from expansion
seeded_questions:
  - "How do I use scry_expand_query?"
  - "What does scry_expand_query return?"
  - "Do I need a subsequent scry_sql call after scry_expand_query?"
  - "scry_expand_query agent call example"
  - "scry_expand_query two-step pattern"
  - "expand then query scry"
  - "mcp__scry__scry_expand_query example"
@scry.entry.end -->

# `scry_expand_query` — usage examples

## What it is

`scry_expand_query` takes a text prompt and returns 5–15 expanded query
strings derived from the project knowledge graph. It is a **planning
tool**, not a search tool. It tells you what to search for; it does not
run the searches.

## Call signature

```
scry_expand_query(prompt: str) → str   # returns JSON
```

The MCP tool name in Claude Code sessions is `mcp__scry__scry_expand_query`.

## Return shape

```json
{
  "original": "<prompt as given>",
  "queries": [
    "<prompt>",
    "<term1>",
    "<term2>",
    "..."
  ]
}
```

- `queries[0]` is always the original prompt.
- Remaining entries are expansion variants: individual key terms, stem
  variants (`"indexing"` → `"index"`), tags adjacent to those terms in
  the knowledge graph, and keywords from the `Also:` clusters of top
  matching doc summaries.
- Length: 5–15 entries. Never empty (falls back to `[original]` if
  no terms survive tokenization).

## Does it need a subsequent `scry_sql` call?

**Yes, always.** `scry_expand_query` only produces the query list; it
does not hit the database for content. The pattern is two steps:

```
1.  scry_expand_query("my prompt")
       → {"queries": ["my prompt", "term1", "term2", ...]}
2.  For each query in queries:
        scry_sql("SELECT id, summary FROM scry__doc
                  WHERE summary LIKE '%{query}%'
                  ORDER BY weight DESC LIMIT 5")
```

Running all returned queries gives broader recall than any single query,
because the expansion surfaces synonyms and graph-adjacent terms the
original prompt may not contain.

---

## Worked examples

### Example 1 — orientation at wake start

**Goal:** understand what's in the knowledge graph about authentication
before reading any files.

**Step 1 — expand:**

```
mcp__scry__scry_expand_query(prompt="auth login session")
```

**Returns:**

```json
{
  "original": "auth login session",
  "queries": [
    "auth login session",
    "auth",
    "login",
    "session",
    "authentic",
    "token",
    "credential",
    "jwt",
    "bearer"
  ]
}
```

**Step 2 — query with each returned string:**

```sql
-- run for each query in the returned list
SELECT id, summary FROM scry__doc
WHERE summary LIKE '%auth%'
ORDER BY weight DESC LIMIT 5;

SELECT id, summary FROM scry__doc
WHERE summary LIKE '%token%'
ORDER BY weight DESC LIMIT 5;

-- or use FTS for multi-term matches
SELECT d.id, d.summary FROM scry__doc d
JOIN scry__doc_fts f ON f.id = d.id
WHERE scry__doc_fts MATCH '"auth" "session"'
ORDER BY d.weight DESC LIMIT 10;
```

**What you gain:** `token`, `credential`, `jwt`, `bearer` arrive from
the `Also:` clusters of auth-related docs that exist in the graph. A
plain `LIKE '%auth%'` query would miss docs whose summary uses `jwt`
or `bearer` without also saying `auth`.

---

### Example 2 — lesson search before attempting a fix

**Goal:** agent encounters a CPU spike in a watcher process and needs
to find prior lessons before guessing at a fix (per constitution's
"scry 5–15 times before fixing" rule).

**Step 1 — expand:**

```
mcp__scry__scry_expand_query(prompt="watcher CPU spike high memory")
```

**Returns (illustrative):**

```json
{
  "original": "watcher CPU spike high memory",
  "queries": [
    "watcher CPU spike high memory",
    "watcher",
    "cpu",
    "spike",
    "high",
    "memory",
    "watch",
    "inotify",
    "observer",
    "overflow",
    "rescan",
    "thread"
  ]
}
```

**Step 2 — search for lessons:**

```sql
SELECT id, summary FROM scry__doc
WHERE kind = 'lesson' AND summary LIKE '%watcher%'
ORDER BY weight DESC LIMIT 5;

SELECT id, summary FROM scry__doc
WHERE kind = 'lesson' AND summary LIKE '%inotify%'
ORDER BY weight DESC LIMIT 5;

SELECT id, summary FROM scry__doc
WHERE kind = 'lesson' AND (
    summary LIKE '%overflow%' OR summary LIKE '%rescan%'
)
ORDER BY weight DESC LIMIT 5;
```

**What you gain:** `inotify`, `overflow`, `rescan`, `thread` come from
tag adjacency and `Also:` clusters of existing watcher/observer docs.
The agent discovers `lesson.scry-inotify-observer-start-before-schedule`
via `inotify` even though the original prompt said "CPU spike."

---

### Example 3 — multi-term technical diagnosis

**Goal:** find designs and specs related to the wake lifecycle inbox
protocol before modifying it.

**Step 1 — expand:**

```
mcp__scry__scry_expand_query(prompt="wake lifecycle inbox followup protocol")
```

**Returns (illustrative):**

```json
{
  "original": "wake lifecycle inbox followup protocol",
  "queries": [
    "wake lifecycle inbox followup protocol",
    "wake",
    "lifecycle",
    "inbox",
    "followup",
    "protocol",
    "boot",
    "backlog",
    "consume",
    "supervisor",
    "dispatch"
  ]
}
```

**Step 2 — query across kinds:**

```sql
SELECT id, kind, summary FROM scry__doc
WHERE kind IN ('design', 'spec')
  AND (summary LIKE '%inbox%' OR summary LIKE '%followup%')
ORDER BY weight DESC LIMIT 10;

SELECT id, kind, summary FROM scry__doc
WHERE kind IN ('design', 'spec')
  AND summary LIKE '%backlog%'
ORDER BY weight DESC LIMIT 5;
```

**What you gain:** `boot`, `backlog`, `consume`, `supervisor`, `dispatch`
arrive from adjacent tag clusters in the wake-runtime docs. The agent
finds `design.wake-lifecycle~ddd12bfa` and `protocol.md` without needing
to remember their exact paths.

---

## Common pitfalls

| Mistake | Correct pattern |
|---------|-----------------|
| Calling `scry_expand_query` and treating the return as search results | The return is a **query plan**, not results. Run `scry_sql` with each. |
| Only using `queries[0]` (the original) | The whole list exists for broader recall. Run all of them. |
| Passing a very long sentence | The tokenizer drops stop words and short tokens. A 3–8 word phrase is a good input length. |
| Expecting LLM-quality synonym generation | Expansion is deterministic/SQLite-only. It surfaces what's already tagged in the graph. New projects with sparse scry coverage get shorter lists. |

## When to call it

- **Any orientation query** where you're not sure what terms the docs
  use — expand first, then query with the returned list.
- **Lesson search before fixing a failure** — the constitution requires
  5–15 scry calls; `scry_expand_query` gives you a ready-made list of
  10–15 query terms in one call.
- **Exploration without a known path** — when you know the domain but
  not the doc path or exact ID.
