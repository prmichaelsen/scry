<!-- @scry.entry
id: design.scry-link-fixer~65414481
kind: design
status: draft
weight: 0.7
tags:
  - "scope:scry-worker"
  - "topic:link-fixer"
  - "link-fixer"
  - "topic:scry-mcp"
  - "scry-mcp"
  - "topic:scry-parse"
  - "scry-parse"
  - "topic:stale-links"
  - "stale-links"
  - "topic:watcher"
  - "watcher"
  - "topic:lint"
  - "lint"
  - "reverse-lookup"
  - "link-table"
summary: >
  Design for scry's Markdown link fixer: detects and optionally rewrites
  stale relative-path targets in inline Markdown links whose text is a scry
  entry ID. Covers link grammar, inert-context suppression, both trigger
  paths (file changed, entry path changed), the reverse-lookup choice (link
  table preferred over body search), the target/index/disk decision table,
  CLI surfaces (check / fix), watcher integration (lint-only, never
  auto-rewrite), concurrent-edit safety, and test plan. Verdict: build with
  changes — watcher produces warnings only; fix is on-demand; link table for
  reverse lookup; scry-spec amendment is optional.
  Also: scry link fixer, stale link, relative path, Markdown link, inline
  link, link text scry id, reverse lookup, scry__link table, link-fixer
  design, scry-parse link-extract, scry-mcp link, scry links check,
  scry links fix, scry__warning stale-link, dangling-link, ambiguous-link,
  watcher lint-only, concurrent-edit safety, link convention, Entry 0023.
rationale: >
  Relative-path link targets go stale when files move; scry already knows
  every ID's current path so it can detect mismatches. Without a design
  document, the feature risks being implemented as an auto-rewriting watcher
  hook — which clobbers concurrent edits in multi-agent repos.
applies: >
  designing the scry link fixer feature, adding link extraction to
  scry-parse, adding a link table to scry-mcp, integrating link-check into
  the watcher, reviewing stale-link warnings, running scry links check/fix
seeded_questions:
  - "How does scry detect stale Markdown links?"
  - "What is the reverse lookup for the link fixer?"
  - "Should the watcher auto-fix stale links?"
  - "scry link fixer design"
  - "link table vs body search reverse lookup"
  - "scry links check fix CLI"
  - "scry__link table schema"
  - "concurrent edit safety link fixer"
@scry.entry.end -->

# Design: scry Markdown Link Fixer

**Status:** draft | **Verdict:** build with changes | **Effort:** 2–3 wakes

---

## 1. The problem

Documents cite other documents by scry ID via inline Markdown links:

    [spec.foo~1a2b3c4d](../spec/spec.foo~1a2b3c4d.md)

When the target file moves, the link target goes stale. scry already holds
the authoritative ID → current path mapping. The fixer uses that to detect
and optionally repair stale targets.

---

## 2. Link grammar

A **tracked link** is an inline Markdown link satisfying:

- Text is a scry entry ID: `{kind}(.{subname})*~{hex8}` optionally
  followed by `.md`.
- Pattern (approximate):
  `\[([a-z][a-z-]*(?:\.[a-z][a-z-]*)+~[0-9a-f]{8}(?:\.md)?)\]\(([^)]+)\)`
- Inline links only. Reference-style links (`[text][ref]`, `[text][]`) are
  out of scope for v1.

**Inert contexts** (links here are skipped, same as the marker parser):

- Fenced code blocks (` ``` ` delimited or indented blocks)
- Inline code spans (`` `...` ``)
- HTML comment blocks

Extraction lives in **scry-parse** as a new module `link_extract.py`,
reusing the existing inert-context state machine from the marker parser.
The module is pure: `extract_links(body: str) -> list[LinkRef]` where
`LinkRef` holds `(text, target_id, raw_target, line_no, start, end)`.

---

## 3. Triggers

Two triggers are both required.

**Trigger 1 — file changes:**
The watcher fires when a file is modified or created. On each indexed file,
re-extract tracked links and upsert them into `scry__link`. Then run the
link-check decision table (Section 5) for all links in that file.

**Trigger 2 — entry path changes:**
The watcher detects `same ID, new path` on surface events. When this fires,
look up all files in `scry__link WHERE target_id = {moved_id}`. Run the
decision table on each linking document.

Without Trigger 2, a file can be moved with no changes to any other file —
per-file scanning never fires for the linking documents.

---

## 4. Reverse lookup: link table (chosen)

Two options were considered.

**Option A — body search (`scry__file` LIKE scan or FTS):**
Search `scry__file.body LIKE '%{id}%'` to find linking docs. No schema
change. But FTS tokenization splits on `.` and `~`, so MATCH semantics are
unreliable. A LIKE scan is a full-table scan: acceptable at a few hundred
files, slow at thousands. The reverse lookup fires on every path change,
so cost compounds quickly.

**Option B — link table `scry__link` (chosen):**
A new join table, populated by the watcher on file indexing:

```sql
CREATE TABLE IF NOT EXISTS scry__link (
    id           INTEGER PRIMARY KEY,
    source_path  TEXT NOT NULL,
    target_id    TEXT NOT NULL,
    raw_target   TEXT NOT NULL,
    link_text    TEXT NOT NULL,
    line_no      INTEGER,
    updated_at   TEXT NOT NULL,
    UNIQUE(source_path, target_id, raw_target)
);
CREATE INDEX IF NOT EXISTS scry__link_target_idx ON scry__link(target_id);
```

Reverse lookup becomes `SELECT source_path FROM scry__link WHERE
target_id = ?` — indexed, O(1). The table is rebuilt (DELETE + re-insert)
per source file on each file indexing event; it stays in sync with the
body index automatically.

Chosen for performance and correctness. The migration is a one-time cost;
the watcher already visits every file on startup surface.

---

## 5. Decision table

For each tracked link in a file:

1. `target_id` ← link text (strip `.md` suffix)
2. `index_path` ← `scry__doc.current_path WHERE id = target_id`
3. `resolved` ← `resolve(raw_target, relative_to=source_path)`
4. `disk_exists` ← `os.path.isfile(index_path)` (or `Path.exists()`)

| Condition                                            | Action                                      |
|------------------------------------------------------|---------------------------------------------|
| `resolved == index_path` and `disk_exists`           | Nothing to do                               |
| `resolved != index_path` and `disk_exists`           | Stale: emit warning; in fix mode, rewrite   |
| `disk_exists is False` (index lags disk)             | Trigger re-surface of that file, re-check   |
| `target_id` absent from index                        | Dangling: emit warning; do not rewrite      |
| Two or more docs carry `target_id`                   | Ambiguous: emit warning; do not rewrite     |

Re-surfacing one file (the "disk_exists is False" row) calls
`scry_surface(paths=[index_path])` and re-evaluates — it does not loop;
if still not found after one surface, treat as dangling.

**Rewrite rule:** the new target is a relative path from the linking
document to `index_path`, computed with `os.path.relpath(index_path,
os.path.dirname(source_path))`. Only the link target (`(...)` portion) is
rewritten. Link text, surrounding prose, and all other content are
unchanged.

---

## 6. Surfaces

### CLI

```
scry links check [PATH...]   # dry-run; prints findings; exits non-zero if any
scry links fix   [PATH...]   # rewrites stale targets; prints diff-style output
```

Without `PATH`, both commands scan the entire indexed project.

Output format (check and fix share the finding format):

```
agent/docs/foo.md:12: STALE   [spec.bar~abc12345] → was: ../bar.md → now: spec/spec.bar~abc12345.md
agent/docs/baz.md:7:  DANGLING [lesson.x~deadbeef]
agent/docs/qux.md:3:  AMBIGUOUS [internal.y~00000000] (2 paths in index)
```

Fix mode emits `FIXED` instead of `STALE` for rewrites, and prints the
count of files changed.

### MCP tool

`scry_links_check(path: str | None = None) -> list[LinkFinding]` —
programmatic dry-run. Returns structured findings. No file writes.

### `scry__warning` integration

The watcher auto-populates `scry__warning` on Trigger 1 and Trigger 2:

```
kind:      stale_link | dangling_link | ambiguous_link
marker_id: (the target_id)
file_path: (the linking file)
message:   human-readable finding
```

This surfaces link health in the existing warning channel
(`scry doctor`, dashboard) without any new UI. Warnings are cleared when
the link is fixed (or the linking file is deleted).

---

## 7. Concurrent-edit safety

**The watcher never rewrites files.** It runs check mode and writes
`scry__warning` rows. No file in the working tree is modified as a side
effect of indexing.

The fix command is on-demand. The owning agent runs it explicitly, reviews
the diff, and commits as a standalone commit — not interleaved with other
edits. This matches the originator's "fix should run as its own commit"
requirement.

The two modes (lint vs fix) are not in tension. The watcher always produces
lint warnings; a track reads those warnings and decides when to run fix as
a separate step.

---

## 8. scry-spec impact

No spec change is required for v1. The link convention is an implementation
behavior, not a spec requirement.

A SHOULD-level note would be appropriate in a future minor spec amendment:

> Links to other entries in Markdown prose SHOULD use the form
> `[{id}]({relative_path})` where `{id}` is the entry ID and
> `{relative_path}` resolves to the entry's current path. Conforming
> tools MAY detect and repair stale targets.

This is additive and non-breaking. It can ship in the scry-mcp README for
v1; the spec amendment is optional.

---

## 9. Component assignment

| Component      | Change                                           |
|----------------|--------------------------------------------------|
| `scry-parse`   | Add `link_extract.py` module (new, non-breaking) |
| `scry-mcp`     | Add `scry__link` table + migration               |
|                | Populate table during surface/watcher indexing   |
|                | Add `link_fixer.py` (check logic, fix logic)     |
|                | Add `scry links check/fix` CLI commands          |
|                | Add `scry_links_check` MCP tool                  |
|                | Extend watcher: Trigger 1 + Trigger 2            |
|                | Extend `scry__warning`: new warning kinds        |
| `scry-spec`    | Optional SHOULD amendment (deferred to v2)       |

Versions: scry-parse → v1.3.1 (new module). scry-mcp → v0.23.0 (new
feature, DB migration required).

---

## 10. Test plan

1. **Move fix:** move a linked file; run `scry links fix`; verify every
   link to it is rewritten to the new relative path and nothing else changes.
2. **Wrong-target-on-edit:** write a link with a wrong target into a file;
   watcher fires; `scry__warning` row appears with kind=stale_link.
3. **Duplicate ID:** create two files with the same ID; run check; verify
   AMBIGUOUS warning, no rewrite.
4. **Dangling link:** write a link to an ID not in the index; run check;
   verify DANGLING warning, no rewrite.
5. **Inert contexts:** links in fenced code blocks and inline code spans are
   not extracted, not checked, not rewritten.
6. **Dry-run is a no-op:** `scry links check` writes no files, DB unchanged
   except `scry__warning` rows.
7. **Reverse lookup populates correctly:** index a file with a tracked link,
   verify `scry__link` row present; delete the file, verify row removed.

---

## 11. Opinion

The problem is real. Stale relative-path links are a maintenance burden in
any project where files move, and scry already holds the data needed to fix
them. The design is tractable.

**On the two modes (rewrite-as-own-commit vs lint-finding):**
I favor lint-finding as the watcher's permanent default, with fix as a
separate on-demand command. The reason: "rewrite as own commit" implies the
tool decides when to commit. That puts commit timing outside the agent's
control and can produce commits that mix link repairs with other work. A
lint warning that an agent reads and fixes explicitly keeps commit
discipline in the agent's hands. The two modes are not exclusive — the fix
command always produces a standalone commit, and the watcher always produces
lint rows — but the watcher must never commit.

**On external users:**
scry is public on PyPI and used by outside developers. Auto-rewriting files
during watcher events would be a trust violation for external users who have
not opted into file mutation. The lint-only watcher default is the right
answer here. `scry links fix` as an explicit opt-in command is acceptable;
silent rewrite during indexing is not.

**On "Entry 0023" in the refinements:**
The originator's refinement notes that the new target must be "relative to
the document doing the linking, per Entry 0023." There is no Entry 0023 in
the constitution as of this wake. This is either a future entry or a draft
note. Relative-path computation is standard Python (`os.path.relpath`) and
needs no constitutional entry — I'm treating it as a prose note, not a
normative dependency.

**What I'd leave out of v1:**
Reference-style links (`[text][ref]`) and HTML `<a href>` links. The inline
link grammar is what the originator defined; extending it widens the parsing
surface without a clear use case in the current substrate.

---

## 12. Verdict

**Build with changes.** Three changes from the original directive:

1. **Watcher is lint-only, never auto-rewrites.** `scry links fix` is the
   rewrite surface; it is on-demand, explicit, and always produces a
   standalone commit.
2. **Link table for reverse lookup**, not body search. Performance and
   correctness justify the one-time migration cost.
3. **scry-spec amendment is deferred** to v1 or later; v1 ships the
   behavior documented in the README only.

Effort: **2–3 wakes.**

- Wake A: scry-parse `link_extract.py` + `scry__link` table +
  watcher Trigger 1 + `scry links check` CLI + `scry__warning` rows.
- Wake B: `scry links fix` rewrite logic + watcher Trigger 2 (reverse
  lookup) + `scry_links_check` MCP tool.
- Wake C (if needed): edge cases, test coverage, polish.
