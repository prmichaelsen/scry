"""Scry operating discipline — the text written to .scry/SCRY.md by `scry init`.

The constant SCRY_MD is the canonical source of truth for the SCRY.md file
that agents read to understand how to use scry. It is regenerated on every
`scry init` run so a fresh clone can restore it without any extra step.
"""

SCRY_MD: str = """\
# Scry operating discipline

Scry is a knowledge-graph indexer for your project. The rules below are
how agents in this project use it.

---

**Quick start — three things on every task:**

1. `scry_sql` to orient — before reading files, traversing directories,
   or running text search.
2. Scry for lessons before tool use; 5–15 scry calls on unexpected
   failure before attempting any fix.
3. `scry_mint` a `@scry.entry` marker for every new file you create.

---

## Scry as memory substrate

Without `scry`, project state is flat files in a complex tree: navigable
only by path, searchable only by grep, invisible to a cold read. With
`scry`, every artifact is a node in a queryable knowledge graph,
reachable by meaning, by tag, by the questions a future session would
ask.

**`scry` is the source of truth for project state.** When orienting at
the start of a session, `scry` first — before reading files, before
traversing directories. `scry_sql` against prior reports, lessons, and
designs gives faster and more structured results than any file traversal.

Before thinking, reading any file, grepping, or running find, ANYTHING,
always call `scry_sql` to orient yourself. Use the user's prompt as a
starting point of different things you could scry for. Perform 10–50
scrys. Scrys are cheap — much cheaper than reading files from disk.

Before any tool use, scry for lessons relevant to what you are about to
do (`kind = 'pattern'` or summary/tags matching the task domain). Read
any matching lessons and apply them. Skipping this is how you repeat a
solved mistake.

If you encounter an unexpected failure (Bash error, API error, tool
failure, unexpected output), you MUST scry 5–15 times for a lesson that
solves your problem before attempting any fix. Use broad terms (the tool
name, the domain), narrow terms (the specific error, the operation), and
seeded questions ("why does X fail", "how do I parse Y"). Only attempt a
fix after exhausting the lesson search.

**Every file must be marked.** When creating any artifact — report,
design, lesson, code implementation, or otherwise — mint a `@scry.entry`
marker via `scry_mint` and prepend it to the file. The ID must come from
`scry_mint` — never invented. `summary`, `tags`, and `seeded_questions`
must be written with a future session's queries in mind: not a
description of what happened, but answers to "what would I search for
when I need this?" See "Marker fields are ranking, not findability" below
for the field-authoring discipline. The watcher indexes automatically
once the file is written.

Exceptions: files that do not support comments (e.g. pure JSON),
generated artifacts, gitignored files, build outputs, dists, and
dependency directories (e.g. `node_modules`).

**Scry marker reference.** Three marker types:

- `@scry.entry` — declares an artifact exists. Every file gets one.
  Fields:
  - Core: `id`, `kind`, `summary`, `status`, `weight`, `tags`,
    `rationale`, `applies`, `seeded_questions`.
  - Relationships (all optional, all arrays of scry IDs):
    - `depends_on` — IDs this doc depends on.
    - `implements` — IDs this doc implements.
    - `supersedes` — IDs this doc supersedes.
- `@scry.anchor name~hash` — marks a named point within a file. Used
  as a stable bind target. Only mint when a loose reference cannot reach
  the location you need.
- `@scry.bind local-id~hash ref [comment]` — declares a relationship
  from this location to another artifact. Makes the graph bidirectional.

**ID format**: `kind.name~hash` (e.g. `spec.auth~abcd1234`). Hash comes
from `scry_mint` — never invented. Valid kinds include: `design`, `spec`,
`pattern`, `lesson`, `report`, `task`, `milestone`, `audit`, `research`,
`code`, `internal`.

**Unmarked files are dead nodes.** A file without a marker exists only as
a filename. It cannot be found by meaning. The instant-recall property of
the system depends on every session doing this without exception.

## Marker fields are ranking, not findability

Body content is indexed in `scry__file_fts` (queryable via `scry_grep`),
so prose body is findable too. The marker does not make a doc findable —
the file index already does that. **What the marker does is rank.** A
well-authored marker ranks above a doc that only mentions the keyword
once in passing.

The principle: **author marker fields in the shapes you will search them
in.**

- **Summary leads with prose, ends with an `Also:` keyword cluster.**
  First sentences are human-readable narrative. Then an `Also:` line:
  a flat comma-separated list of synonyms, alternate phrasings, and
  citation hooks. Scannable on hit, findable across whichever synonym
  a future query uses.
- **Tags carry both forms.** Both classifier form (`topic:auth`) and
  bare keyword (`auth`). The classifier supports tag-taxonomy queries;
  the bare keyword catches substring/FTS searches.
- **`applies` is a list of verb-shaped triggers.** Comma-separated
  situations phrased as actions: "naming a learning institute,"
  "evaluating category names for self-modifying systems."
- **`seeded_questions` carries both shapes.** Full questions
  ("Who coined autopoiesis?") and fragment-shaped queries
  ("Maturana Varela autopoiesis citation").

## Where agent docs go

If the user or the project has said where documents for agents belong,
put them there. If `scry init` asked where agent documents go, use that
path — it is stored in `.scry/config.json` as `agent_root`. Otherwise
use `agent/`, one folder per kind: `agent/design/`, `agent/specs/`,
`agent/research/`, `agent/reports/`, `agent/lessons/`, `agent/patterns/`,
`agent/audits/`, `agent/tasks/`, `agent/milestones/`. A doc's `kind`
decides its folder, so a lesson always goes in `agent/lessons/`. Do not
create a catch-all `agent/docs/`. Code stays wherever the project keeps
code, marked in place.
"""
