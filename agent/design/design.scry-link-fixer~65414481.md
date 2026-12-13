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
  watcher lint-only, concurrent-edit safety, link convention, Entry 0023,
  auto-fix mode, link_fix_mode, compare-and-swap write, CAS write,
  scope.link_fix, skip_uncommitted, link_rewritten warning, temp-file rename,
  hash check, opt-in auto-fix, watcher auto-fix, config.toml link_fix_mode.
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
  - "How does the watcher auto-fix mode work?"
  - "link_fix_mode config scry"
  - "compare and swap write link fixer"
  - "CAS write hash check scry"
  - "skip_uncommitted link_fix"
  - "watcher auto rewrite opt-in"
  - "link_rewritten scry__warning"
@scry.entry.end -->

# Design: scry Markdown Link Fixer

**Status:** draft | **Verdict:** build with changes | **Effort:** 3–4 wakes

> **Revision 2026-12-13** — Added opt-in auto-fix mode for the watcher
> (Sections 7a–7d). Originator directive: "copy to temp, only copy back if
> hash unchanged; configurable, off by default." Watcher still defaults to
> lint-only. Auto mode rewrites stale links in-place using a compare-and-swap
> write, records every rewrite in `scry__warning` as a new `link_rewritten`
> kind, and applies scope config from `[scope.link_fix]`. Config errors are
> now surfaced as warnings rather than ignored. Effort estimate extended to
> 3–4 wakes. See Sections 7a–7d for mechanics; Section 12 for updated verdict.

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

## 7. Watcher modes and concurrent-edit safety

**Default (lint mode):** The watcher runs check mode and writes
`scry__warning` rows. No file in the working tree is modified. This is the
permanent safe default and the correct choice for projects that did not
opt into file mutation.

**Auto mode (opt-in):** When `link_fix_mode = "auto"` in
`.scry/config.toml`, the watcher rewrites stale links in-place using a
compare-and-swap write (Section 7b). Every rewrite is recorded as a
`link_rewritten` warning (Section 7c). This mode implies accepting that
files may change on disk between watcher events.

The fix command (`scry links fix`) is always available on-demand,
regardless of the watcher mode. It is the appropriate surface for agents
that want to review before committing.

---

## 7a. Configuration

`link_fix_mode` lives in `.scry/config.toml`, under the `[link_fix]` table.
The existing `body_mode` + `[scope.body]` pattern is the template.

```toml
# .scry/config.toml

link_fix_mode = "lint"            # "off" | "lint" | "auto"; default "lint"
skip_uncommitted = false          # apply auto-fix to uncommitted files too

[scope.link_fix]
include = ["**/*.md"]             # optional; default: all indexed files
exclude = []                      # optional glob list
```

`link_fix_mode` values:
- `"off"` — no link checking or fixing (watcher skips entirely)
- `"lint"` (default) — watcher runs check, writes `scry__warning` rows, no
  rewrites
- `"auto"` — watcher applies CAS rewrites (Section 7b)

`skip_uncommitted = false` (default) — file rewrites apply to uncommitted
files. The hash check (Section 7b) already guards against clobbering an
active edit in progress. The reflection project's working tree is never
clean, so a default skip-uncommitted would disable the feature there.

**Always excluded, regardless of `[scope.link_fix]` globs:**
- `**/reports/**` — wake reports are an append-only record
- `**/.instances/**`
- Files inside git worktrees (detected via `.git` file or `gitdir:` pointer
  in a subdir)

**Bad config is a warning.** Today `_load_config_toml` returns `{}` on a
parse error and unknown keys fall back to defaults silently. With auto-fix,
silent mis-config carries real risk. Config parse errors and unknown
`link_fix_mode` values MUST be recorded as `scry__warning` rows of kind
`link_fix_config_error` and the watcher falls back to `"lint"` mode.
Warnings are stored (not pushed) — delivery is the agent's responsibility
via `scry doctor` or the dashboard.

---

## 7b. Compare-and-swap write

Auto mode uses a compare-and-swap (CAS) pattern to guard against clobbering
concurrent edits.

**Symlinks.** Resolve the source path to its real file before all operations:
`real_path = os.path.realpath(source_path)`. Many reflection paths are
symlinks (`agent/projects/scry` → `/mnt/ext/scry`), and `os.replace` onto a
symlink replaces the link with a plain file. Preserve the original file's
mode via `stat.filemode`.

**Write sequence:**
1. Read the file: `original = real_path.read_bytes()`
2. Compute: `original_hash = sha256(original)`
3. Apply the stale-link rewrite to produce `new_content`
4. Write `new_content` to a temp file in the **same directory** as
   `real_path` (not `/tmp` — same-filesystem rename is atomic;
   cross-filesystem rename is not):
   `tmp = real_path.parent / f".scry-link-fix-{uuid4().hex[:8]}"`
5. Re-read and re-hash: `current_hash = sha256(real_path.read_bytes())`
6. If `current_hash != original_hash`: discard `tmp`, leave warning
   as-is, log "hash changed before replace — skipping".
7. Otherwise: `os.replace(tmp, real_path)` and preserve file mode.

**The residual race** (between step 5 and step 7) is a narrow window —
microseconds in practice. If another process saves between re-hash and
replace, that save is clobbered. This is the same risk accepted by all
auto-formatters (gofmt, Black, prettier). It is acceptable for a
background link fixer; callers should be aware they are opting into this.

**Self-triggering.** The watcher's own write produces a file event that
re-fires Trigger 1. On the second pass, the link is no longer stale (the
rewrite fixed it), so the check produces no warning and no second write.
The loop terminates in one iteration. This relies on the watcher correctly
re-extracting links from the updated content, which is the same code path
as any other file event.

**Editor buffers and Claude Code.** A file open in an editor or tracked by
a Claude Code agent changes on disk. Claude Code's Edit/Write tool will get
"file modified since read" on its next attempt to edit that file. This is
expected behavior when auto-fix is enabled — the agent must re-read the
file before editing. This is a user-visible consequence of enabling auto
mode; it belongs in the README/SCRY.md operating-discipline text.

---

## 7c. Traceability — `link_rewritten` warning

Every CAS rewrite records a `scry__warning` row immediately after
`os.replace` succeeds:

```
kind:      link_rewritten
marker_id: (the target_id whose link was fixed)
file_path: (the file that was rewritten)
message:   "auto-fixed: [<target_id>](old_target) → (<new_target>) at line <N>"
```

A track that finds an unexpected diff can query
`SELECT * FROM scry__warning WHERE kind = 'link_rewritten' ORDER BY
detected_at DESC` to trace every scry-triggered rewrite.

Warnings are **stored, not pushed.** No delivery channel exists for
`scry__warning` rows (decided 2026-12-13 by originator). Agents read them
via `scry doctor`, `scry_sql`, or the dashboard's warnings surface.

---

## 7d. Commit-attribution note

Rewrites written by the watcher land in the same checkout as all other
agents. The next `git commit` by any agent sweeps them in under that
agent's message. The content is correct (it was a stale link); the
attribution is to the wrong agent.

Acceptable as the working pattern. The alternative — scry committing itself
— would contend for `.git/index.lock` while other wakes hold it, creating
lock errors that interrupt indexing. The traceability record (Section 7c)
lets any reader identify scry-originated changes in the diff after the fact.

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
|                | Add `link_fixer.py` (check logic, fix logic,     |
|                |   CAS write)                                     |
|                | Add `scry links check/fix` CLI commands          |
|                | Add `scry_links_check` MCP tool                  |
|                | Extend watcher: Trigger 1 + Trigger 2            |
|                | Extend `scry__warning`: stale_link,              |
|                |   dangling_link, ambiguous_link,                 |
|                |   link_rewritten, link_fix_config_error          |
|                | Config: `link_fix_mode`, `skip_uncommitted`,     |
|                |   `[scope.link_fix]`                             |
| `scry-spec`    | Optional SHOULD amendment (deferred to v2)       |

Versions: scry-parse → v1.3.1 (new module). scry-mcp → v0.26.0 or
v0.25.x minor (new feature, DB migration required; version TBD at
implementation time).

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

**Build with changes.** Four changes from the original directive:

1. **Watcher defaults to lint-only.** Auto mode is opt-in via
   `link_fix_mode = "auto"` in `.scry/config.toml`. The watcher never
   auto-rewrites without explicit config.
2. **Link table for reverse lookup**, not body search. Performance and
   correctness justify the one-time migration cost.
3. **scry-spec amendment is deferred** to v1 or later; v1 ships the
   behavior documented in the README only.
4. **Auto-fix is added with the CAS pattern described in Sections 7a–7d.**
   I accept all four design points from the control session's proposal with
   one addition: `bad config is a warning, not a silent fallback`.

**On the residual write race (Section 7b):** The window between re-hash and
`os.replace` is narrow but non-zero. I accept it as equivalent to the risk
accepted by every auto-formatter. The hash check eliminates the common case
(concurrent save during the read-rewrite cycle); the residual microsecond
race is the agreed cost of background auto-fixing.

**On delivery being out of scope:** Correct. `scry__warning` rows for
`link_rewritten` and `link_fix_config_error` are stored. No delivery channel
is designed or needed here.

Effort: **3–4 wakes.** (Increased from 2–3 for auto-fix config,
CAS write, traceability records, `link_fix_config_error` warning kind,
and README/SCRY.md operating-discipline updates.)

- Wake A: scry-parse `link_extract.py` + `scry__link` table +
  watcher Trigger 1 + `scry links check` CLI + `scry__warning` rows +
  `link_fix_mode` config plumbing (off/lint only; auto config parsed
  but falls back to lint until Wake B).
- Wake B: CAS write logic + auto mode + watcher Trigger 2 (reverse
  lookup) + `link_rewritten` warning kind + `link_fix_config_error`
  warning kind + `scry_links_check` MCP tool.
- Wake C: `scry links fix` rewrite logic + test coverage for CAS write,
  scope config, symlink handling.
- Wake D (if needed): edge cases, polish, README/SCRY.md update.
