# Changelog

All notable changes to scry are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.52.22] - 2026-12-28

### Changed

- `tools/list` marks `scry_sql` with `_meta`
  `{"anthropic/alwaysLoad": true}`, so Claude Code puts its definition in a
  session's first request instead of deferring it behind `ToolSearch`. No
  other tool is marked. Name, input schema and description are unchanged.
- The `mcp` dependency floor is now 1.19 (was 1.0), the first release whose
  `FastMCP.tool` takes `meta`.

## [0.52.21] - 2026-12-28

### Added

- `scry prune-docs --ids-file <path> [--dry-run] [project]`: deletes the listed
  `scry__doc` rows that have no file (`current_path` is NULL), with their tag,
  question, anchor, bind, edge and full-text rows. A listed row with a file is
  kept, as is any row not listed. It commits 200 ids at a time, so it runs
  beside a live daemon and MCP servers. `--dry-run` prints the count and opens
  the index read-only.

## [0.52.20] - 2026-12-28

### Changed

- The sweep walk is paced to 15% of a core (was 20%), and the idle gap
  between sweeps is 10 s. At 20% a few 5 s samples still read 26% or more.

## [0.52.19] - 2026-12-28

### Fixed

- The periodic sweep's walk is paced to about 20% of one core. It used to
  run flat out (about 5.4 s of CPU on a 91k-file project, every 60 s), so
  a short CPU sample that overlapped it read about 100%. A sweep now takes
  longer in wall time. The idle gap required between two sweeps is 15 s.

## [0.52.18] - 2026-12-27

### Added

- `[scope.body_large]` in `.scry/config.toml` (`include`, `exclude`,
  `max_kb`): files it names may have their body indexed up to `max_kb`
  instead of the fixed 128 KB, so large source files are found by
  `scry_grep`. Without the table nothing changes.

## [0.52.17] - 2026-12-27

### Fixed

- A file event whose index write failed with "database is locked" or "busy"
  was dropped until the next sweep. The watcher now queues it again after 1,
  5 and 15 seconds, then logs the path and leaves it to the sweep.
- A restarted daemon wrote its pid over the old one without truncating
  `daemon.lock`, so a shorter pid kept trailing digits and `scry daemon stop`
  signalled the wrong process id.

### Added

- The watcher logs any event that takes 2 seconds or more, with the number of
  events queued behind it, and any run of 8 seconds or more in which the
  write queue never emptied, with the number of events of each kind.

## [0.52.16] - 2026-12-27

### Added

- `[watch] respect_ignore_files_in = ["dir"]`: under these folders the
  watcher applies `.gitignore` and `.scryignore` as `surface` and the sweep
  do. An ignored folder gets no watch and an event for an ignored file is not
  indexed. Empty by default.

### Changed

- The periodic sweep no longer holds up new files. It ran whole on the one
  writer thread, so a file saved during a sweep waited for it to end (10 s
  typical, over 100 s at worst on a large project). The walk and comparison
  now run on their own thread with a read-only connection, and only the
  writes go to the writer, in small steps behind any file event. One thread
  serves every sweep, so memory stays flat.
- Dependency folders (`node_modules`, `dist`, `.venv`, `__pycache__`, dot
  folders) no longer get an inotify watch. Their events were already
  dropped. For projects that set `scan_exclude_subdir_names`, the folders it
  lists are not watched either, and a file event inside one is ignored, as
  the sweep and `surface` already do.
- Projects that set `scan_project_dirs`: each linked project is now watched
  through its link path, so its files are indexed as they are saved instead
  of by the next sweep. Its own `.gitignore` and `.scryignore` apply to
  watches and events. This takes effect only where the folder is not listed
  in `exclude_dirs`. Before, such a watch was on the link's target and every
  event from it was dropped. Each linked folder costs one inotify watch
  (`fs.inotify.max_user_watches`). Projects that do not set
  `scan_project_dirs` behave as before.

## [0.52.15] - 2026-12-27

### Fixed

- The periodic sweep cleared `missing_since` on any flagged row whose file
  was on disk, so a row retired because its id was replaced (a placeholder
  swapped for a minted id) came back live in the same sweep, undoing the
  0.52.11 fix in a running daemon. The sweep now clears the flag only while
  the file still holds the id. Rows revived this way stay live until a
  `surface`, which retires them.

## [0.52.14] - 2026-12-26

### Fixed

- A copy of a marker could take its id from the owning file, because the
  file indexed last won. A saved system prompt, which holds the entry blocks
  of every file it included, took ids this way. A file's header marker (its
  first entry block, opening in the first 40 lines) now keeps the id against
  any claim from further down another file. The duplicate is still recorded
  as a `duplicate_id` warning, and a losing copy no longer removes the
  owner's anchors or binds. Two files that both hold an id as their header,
  or both hold it further down, behave as before: the file indexed last wins,
  so a move by copy and delete still follows the new file.

## [0.52.13] - 2026-12-25

### Security

- The watcher stored the text of gitignored files, secret files among them,
  in `scry__file.body`, readable with `scry_sql` and `scry_grep`. No body is
  now stored for anything under a `secrets/` or `.secrets/` directory, for
  `.env` and `.dev.vars` files, or for files matched by `.gitignore` or
  `.scryignore`, whichever path indexes them. A full `surface` blanks such
  rows. New `scry purge-bodies [path]` blanks them and rewrites the database
  file so the deleted text is gone.

### Fixed

- A session that had not loaded `scry_sql`'s description could not learn the
  argument's name or `scry__doc`'s columns. The server instructions now name
  the argument (`query`) and list the columns, and a "no such column" error
  lists them too. A guessed path column (`path`, `file_path`, `source_path`
  and the like) is told `current_path`, and an aliased name (`d.tags`) gets
  the hint the bare name gets.
- A deleted file's `scry__file` row and full-text entry are removed by the
  periodic sweep and by an unforced `surface`, not only by the watcher's
  delete. A file behind a link whose target is gone counts as gone and is read
  again when it returns. A file that cannot be `stat`ed because of a
  permission or I/O error keeps its row, and a forced `surface` no longer
  drops rows under a directory it could not list.
- A marker with an unquoted date in `extras` aborted the whole `surface` walk
  (`Object of type date is not JSON serializable`), the daemon's startup scan
  included. Dates are stored as ISO text.
- The watcher ignored `body_mode`, `[scope.body]` and `[scope.entry]`,
  `[scope.anchor]`, `[scope.bind]`, so a file's row depended on which path
  indexed it. The settings are now read where the row is written. A file
  whose body is not stored keeps an mtime-only row and loses any text stored
  earlier.

- `scry_scrub`'s marker stripper closed a block on any line that contained
  `@scry.<type>.end`, including prose that mentioned it and lines with text
  after it. It now follows scry-spec 1.3.3 FR1: only a line that is the
  sentinel alone, plus host comment delimiters, closes a block. Tests 35 to 37
  are in `tests/test_closing_sentinel.py`. Parsing is still done by scry-parse,
  whose Python release 1.3.0 closes on the loose form; two strict xfail tests
  mark that until scry-parse is fixed.

## [0.52.12] - 2026-12-19

### Fixed

- A marked file written into a directory created after the daemon started could
  stay unindexed indefinitely. The inotify observer watched a new directory only
  after reading its create event, so a file written in between raised no event,
  and the periodic sweep walked only `exclude_dirs` paths and track trees, never
  the watched ones. The observer now lists a new directory after watching it and
  reports the files it finds, and the periodic sweep also walks every top-level
  directory the watcher covers (a root nested under another root is walked once).

## [0.52.11] - 2026-12-18

### Fixed

- A file whose `@scry.entry` id was replaced (for example a `~PENDING`
  placeholder swapped for a minted id) kept the old id's `scry__doc` row live
  with `missing_since` NULL. `reindex_file` upserted the ids now in the file
  but never looked at the rows already at that path. It now flags the other
  live rows at the path missing and drops their anchors, binds and edges (the
  same treatment `handle_file_deletion` gives a removed file). `surface()` did
  the same blind spot twice over: its sweep only flagged rows whose path was
  not walked, and its "clear stale missing flag" branch would have revived
  a retired row. The sweep now parses the file of any path that has a flagged
  row or more than one live row and flags exactly the ids the file does not
  hold, so a database written by an older scry heals on the next `surface`.

## [0.52.10] - 2026-12-17

### Fixed

- The indexer and watcher never open the live index DB or its sidecars. The
  daemon watched its own data directory when `.scry` is a symlink (reflection:
  `.scry -> agent/drivers/@local/scry`, no dot part in the real path), got
  `IN_CLOSE_WRITE` for `project.db-shm`, and `reindex_file` -> `_is_binary`
  opened and closed it. POSIX drops every fcntl lock a process holds on a file
  when it closes any descriptor for it, so the daemon lost its SQLite DMS lock;
  the next process to open the DB truncated `-shm` to 3 bytes and the daemon
  died with SIGBUS in a write. `is_scry_own_db_file` (name `project.db*` or
  real path under the resolved data dir) now short-circuits
  `_Handler._excluded`, `reindex_file` and `_is_binary`.

## [0.52.9] - 2026-12-17

### Fixed

- The daemon no longer opens SQLite files. `reindex_file` skips `*.db`, `*.sqlite*`
  and their `-shm`/`-wal`/`-journal` sidecars before any read. Reflection's
  `.scry` is a symlink into a non-dot directory the daemon watches, so each
  write to `project.db-shm` reached `_is_binary`, which opened and closed the
  file. Closing any descriptor on a SQLite file releases all of the process's
  POSIX locks on it; the next opener then truncated the wal-index to 3 bytes
  under the daemon (SIGBUS in a SQLite write, repeated every few minutes).
- The daemon no longer unlinks the WAL-index (`project.db-shm`) while another
  process has it open. Startup already checked; `stop()` and the
  write-connection reconnect removed it unconditionally, so a daemon restart
  left any process with a mapped wal-index (a dispatcher write, a `scry serve`
  reader) on the old inode while the next daemon created a new one. Two
  wal-indexes over one WAL corrupt the DB and end in SIGBUS inside SQLite
  writes. All three sites now go through `_unlink_shm_if_unshared`.
- `_shm_has_other_openers` compares the resolved path. `/proc/<pid>/fd` links
  are always resolved, so a DB reached through a symlinked data directory
  (reflection: `.scry -> agent/drivers/@local/scry`) never matched a holder and
  the startup guard was a no-op there.

## [0.52.8] - 2026-12-17

### Fixed

- `scry surface --rebuild` re-checks `daemon.lock` immediately before the
  swap and refuses with `RebuildAbortedError` (keeping `project.db.new`) if a
  daemon appeared while the rebuild ran. Previously only the start of the run
  was guarded; a daemon respawned by any MCP client during a long rebuild had
  its WAL replayed onto the swapped-in file and kept writing to the unlinked
  inode.
- After the swap, the old DB's `project.db-wal` / `project.db-shm` are moved
  aside as `*.stale-after-swap-<ts>` so no reader replays old frames onto the
  new file.

### Added

- The daemon enables `faulthandler`, so a fatal signal (SIGSEGV, SIGBUS,
  SIGABRT) writes thread stacks to `daemon.log` instead of exiting silently.

## [0.52.7] - 2026-12-17

### Fixed

- A file deleted and recreated at once (a tool rewriting tracked files, a
  branch switch) could leave its docs flagged `missing_since` while the file
  was on disk, with no later event to clear the flag.  Two causes:
  the watcher's debounced delete was queued without checking that the path
  was still absent (the modify path already checked), and `upsert_doc()`
  returned early for an unchanged marker even when the doc was flagged
  missing, so the re-index never cleared the flag or restored the edges the
  deletion handler had dropped.  The watcher now drops a delete whose file
  exists (at enqueue and again at run time), and an unchanged but flagged doc
  goes through the full upsert.  A genuine deletion still flags the doc.
  Rows already flagged heal on the next full `surface()` pass (daemon start
  or overflow rescan) or by calling `scry_surface`; no file edit is needed.

## [0.52.6] - 2026-12-16

### Added

- **`[watch] scan_project_dirs`** (opt-in).  Directories whose children are
  independent sub-projects (reflection: `agent/projects`, mostly symlinks
  to sibling repos).  `surface()` and the periodic sweep scan each child
  as its own root: the child's own `.gitignore`/`.scryignore` apply, the
  parent's do not (a parent that gitignores `agent/projects/` hid every
  linked repo), child symlinks are followed, files keep their apparent
  `<dir>/<child>/...` path so a linked repo cannot create duplicate rows,
  and dangling symlinks are skipped.  Scan only; no watches are added.
- **`[watch] scan_exclude_subdir_names`** (opt-in).  Bare directory names
  pruned from both scan walks at any depth, for build output the built-in
  `EXCLUDED_DIRS` does not cover (`build`, `Library`, `worktrees`, ...).

### Fixed

- A doc flagged `missing_since` while its tree was scan-excluded stayed
  flagged after the tree was scanned again, because the mtime cache skipped
  the unchanged file and `reindex_file()` never ran.  `surface()` and
  `sweep()` now clear the flag for files they walk.  Behaviour for configs
  without the new keys is otherwise unchanged.

## [0.52.5] - 2026-12-15

### Fixed

- **Files over 4 MiB are no longer parsed for markers.**  `reindex_file()`
  read and parsed every file in full on each write event.  An append-only
  log under a watched path (on the reflection project,
  `agent/runtime/events/<date>.jsonl`, 320+ MB and written many times a
  second) was re-read and re-parsed on every debounced event, keeping the
  writer thread at about 90-100% CPU even with nothing else to index.
  `reindex_file()` now returns an empty result for files larger than
  `MAX_INDEXABLE_FILE_BYTES` (4 MiB, `scry.config`).  Marker files are
  hand-written documents; no real one approaches that size.  Docs already
  indexed from a file that later grows past the limit are left as they
  are.

## [0.52.4] - 2026-12-15

### Fixed

- **Periodic rescan no longer pins the daemon near 100% CPU on very
  large trees.**  With `[watch] periodic_rescan_s` set, each tick ran a
  full `surface()` pass.  On a ~34k-file project (about 26k files under
  `agent/runtime/tracks`) one pass took about as long as the 60 s
  interval, so the writer thread never idled and the hourly health probe
  failed on CPU and on canary latency.

  When `exclude_dirs` or `watch_track_tree_dirs` is configured, the tick
  now runs `scry.service.sweep.sweep()` over those paths instead: one
  `os.scandir` walk with one `stat` per file, compared against the
  `scry__file` mtime cache; only files whose mtime changed go through
  the gitignore/scryignore check and `reindex_file()`.  It prunes the
  same things `surface()` prunes (dot-directories, `EXCLUDED_DIRS`,
  `scan_exclude_dirs`, `exclude_filenames`), soft-flags docs whose file
  is gone, and does not follow directory symlinks.  Measured on the
  reflection project: 0.35 s CPU per pass (about 0.6% of one core at a
  60 s interval), versus about 60 s.  The latency guarantee is
  unchanged: a marker change in a path without an inotify watch is
  indexed within one interval.  Projects with neither setting keep the
  full `surface()` periodic rescan.

## [0.52.2] - 2026-12-15

### Fixed

- **`surface(rebuild=True)` no longer produces a near-empty rebuilt DB
  (the "6-doc rebuild" incident).** The mtime-skip optimization loaded
  its cache from the live DB connection (`conn`). In rebuild mode
  `conn` is the fully-populated live index while the write target
  (`_wconn`) is a fresh empty DB; every file matched the cache and was
  skipped, leaving the new DB with only the handful of files changed
  since the last daemon write. Fix: `rebuild=True` now starts with an
  empty mtime cache so every file is re-parsed and the rebuilt DB is
  fully populated. `rebuild=True, force=True` already bypassed mtime
  skip; this change applies the same behavior when `force` is omitted.

- **`surface(rebuild=True)` now refuses to run while the scry daemon
  owns the index.** A one-shot rebuild that swaps in a fresh DB severs
  the daemon from its index inode: the daemon keeps writing to the
  now-unlinked old file while callers query the near-empty new one.
  `surface()` now attempts a non-blocking `fcntl.flock(LOCK_EX)` on
  `daemon.lock` before starting a rebuild; if the lock is held it
  raises `RuntimeError` with a message telling the caller to stop the
  daemon first or route the operation through it.

- **`surface(rebuild=True)` now refuses to swap in a rebuilt DB that
  has fewer docs than the live one** (without `--force`).  After
  building the new DB, the doc count is compared; if the new DB would
  be a regression the swap is aborted and `RuntimeError` is raised,
  leaving the new DB on disk as `project.db.new` for inspection.
  `--force` overrides this guard.

- **`surface(rebuild=True)` now preserves the old DB as a dated copy
  before the atomic swap.**  The backup is named
  `project.db.pre-rebuild-<ISO-timestamp>` and is a best-effort
  `shutil.copy2`; failures are non-fatal and do not block the swap.

## [0.47.2] - 2026-12-15

### Fixed

- **`surface()` and `_walk_project()` now respect `exclude_dirs` config.**
  `_walk_project()` uses `os.walk(followlinks=True)`, which follows all
  directory symlinks. On the reflection project, `agent/projects/` contains
  29 symlinks to external project trees (iris, stagebase, cleanbook-tanstack
  with pnpm node_modules, etc.). Even with `agent/projects` in `exclude_dirs`,
  the daemon's catch-up scan was descending into all 29 linked projects,
  eventually reaching millions of files and hanging at 95% CPU for 10+ minutes
  without completing. Added `exclude_dirs` parameter to `_walk_project()`: dirs
  whose apparent path (relative to project root, through symlinks) matches an
  `exclude_dirs` entry are pruned from `os.walk`'s `dirnames` before descent.
  `surface()` loads `get_watch_exclude_dirs()` automatically and passes it to
  `_walk_project()`, making the scan and the inotify-watch set consistent.
  Result: reflection project scan goes from 100k+ files (timeout) to 2190 files
  in 1.3 seconds with `exclude_dirs = ["agent/runtime/tracks", "agent/projects"]`.

## [0.47.1] - 2026-12-15

### Fixed

- **`_setup_existing_symlink_observers()` now respects `exclude_dirs`.**
  When `agent/projects` (or any parent path) is in `exclude_dirs`, the
  daemon no longer adds recursive inotify watches for the 20+ linked
  project directories. Previously, even with `agent/runtime/tracks`
  excluded, `_setup_existing_symlink_observers()` unconditionally
  registered recursive watches for all symlink targets (iris, stagebase,
  agentbase, etc.), exhausting ~77 000 of the 250 108 available inotify
  watches and pinning CPU at 95% for 10+ minutes during watch registration.
  Add `"agent/projects"` to `exclude_dirs` in `config.toml` to suppress
  this. The cold scan on startup still indexes linked project files; only
  live-watch coverage is dropped (each linked project has its own daemon).

### Added

- **`[watch] periodic_rescan_s` config option.** When set, the daemon
  arms a background timer that calls `surface(force=False)` every N
  seconds. This provides indexing coverage for directories in
  `exclude_dirs` that have no inotify watches. Set to a value below the
  health-probe timeout (120 s) to ensure the scry-health-monitor canary
  file (at `agent/runtime/tracks/scry-health-monitor/canary.md`) is
  indexed within the probe window. Example: `periodic_rescan_s = 60`.

## [0.47.0] - 2026-12-15

### Added

- **`[watch] exclude_dirs` config option (inotify overflow fix for large
  projects).** Projects with high-churn operational directories (e.g.
  `agent/runtime/tracks` on the reflection substrate) exhaust the kernel
  inotify event queue (default 16 384 events), triggering a continuous
  overflow→rescan→overflow doom loop at 90–95% CPU. The new
  `exclude_dirs` list in `config.toml` names directory paths (relative
  to project root) that the daemon will NOT register inotify watches for.
  Events from excluded directories never enter the kernel queue, so
  overflow stops. The cold scan (`surface(force=False)`) still picks up
  changes in excluded directories on each overflow-triggered or scheduled
  rescan, so no markers are permanently lost — they are indexed with
  higher latency. The `_Handler._excluded()` Python-level filter is also
  updated as belt-and-suspenders for events that arrive via symlink
  observers. See config.toml `[watch] exclude_dirs` documentation.

## [0.46.0] - 2026-12-15

### Fixed

- **WAL split-brain during daemon startup (disk I/O error on running
  daemon).** Opening `_write_conn` late in `DaemonServer.start()` left
  a window between daemon start and `_catch_up_scan()` where an external
  read-write connection could checkpoint-truncate the WAL, leaving SHM
  `mxFrame` stale. Fix: open `_write_conn` at the top of `start()`,
  before `run_migrations()` and `_catch_up_scan()`. Pass the already-open
  connection to both. Have `_catch_up_scan()` use `_write_conn` directly.
  SIGTERM hang (busy daemon) now has a 5 s busy-timeout before SIGKILL.

## [0.45.0] - 2026-12-15

### Fixed

- **WAL unlinked by external read-write connection.** Non-daemon processes
  (e.g. scry MCP tool calls) that opened the DB in read-write mode were
  deleting the WAL file on close (last-RW-connection semantics). The
  daemon's fd kept the unlinked inode alive, but new readers saw an empty
  WAL (new inode) and read a stale database. Fix: all non-daemon
  connections now use `sqlite3.connect("file:...?mode=ro", uri=True)`.
  Read-only connections never trigger WAL cleanup on close.

## [0.44.0] - 2026-12-15

### Known Issue

**Stale-SHM `disk I/O error` can recur inside a running 0.44.0 daemon.**
Observed 2026-12-15: a running daemon that accumulated write pressure
re-entered the stale-SHM state and returned `disk I/O error` to all
readers. The daemon may also hang at high CPU and become unresponsive
to SIGTERM. The 0.44.0 fix covers the startup path only; the
in-process recurrence path is under investigation.

**Workaround:** back up `.scry/data/project.db`, kill the daemon
(`kill -9 <pid>` if SIGTERM is ignored), then restart. The startup
SHM cleanup resets the stale SHM automatically on the next start. A
follow-on release addressing the in-process path is in progress.

### Fixed

- **Daemon startup SHM cleanup: stale WAL-index from SIGKILL recovery.**
  When the daemon process is killed via SIGKILL (or any path that bypasses
  `stop()`), SQLite's WAL-index shared-memory file (`.db-shm`) survives on
  disk with stale `mxFrame` data. The next daemon startup opens the DB,
  finds a non-zero `mxFrame` in the stale SHM, and returns "disk I/O error"
  for all readers. v0.44.0 adds SHM cleanup in `start()` before running
  migrations: if `.db-shm` exists and contains a non-zero `mxFrame` while
  the WAL file is absent or zero-length, the SHM file is deleted so SQLite
  begins with a clean state. This covers the SIGKILL recovery path that
  v0.43.0's `stop()`-side SHM delete could not reach.

## [0.43.0] - 2026-12-15

### Fixed

- **Daemon shutdown SHM cleanup: stale WAL-index on clean restart.** When
  the daemon exits normally, SQLite's `os._exit(0)` path does not guarantee
  that the `MAP_SHARED` mmap backing the WAL-index shared-memory file is
  flushed to disk. The result is a stale `.db-shm` with `mxFrame > 0` while
  the WAL file is 0 bytes, causing "disk I/O error" for all readers on the
  next daemon startup. v0.43.0 adds an explicit SHM delete in `stop()` after
  closing the connection, ensuring clean state on the next open.

- **Health probe connection leak: 30-connection accumulation in canary
  loop.** `check_scry_health.py`'s canary loop opened an MCP connection per
  iteration and never closed it. After 30 health checks (≈30 minutes at
  1/min), the daemon had 30 open client connections against the same DB, all
  competing for write locks. v0.43.0 uses a context manager around each
  client connect/disconnect to guarantee cleanup.

## [0.42.0] - 2026-12-15

### Fixed

- **Watcher `_rescan_pending` stuck True after rescan completes.** The flag
  was set to `True` on overflow and never reset after the rescan task ran,
  causing all subsequent modify/delete events to be permanently skipped. The
  fix resets `_rescan_pending` to `False` immediately after the rescan
  completes in the writer loop.

- **Tool connections use read-only mode (n=0 sibling check).** MCP tool
  connections (`scry serve`) now open the SQLite DB in read-only mode
  (`?mode=ro`) to avoid write-lock contention with the daemon's exclusive
  writer connection.

## [0.41.0] - 2026-12-15

### Fixed

- **Watcher connection recovery: `conn.rollback()` after SQLite errors.**
  When the watcher's DB connection hits a lock error mid-write, any
  uncommitted transaction held on the connection prevents subsequent writes
  from succeeding. v0.41.0 calls `conn.rollback()` in the exception handler
  before retrying, releasing the implicit transaction.

- **Conditional heartbeat: suppress heartbeat writes when DB is locked.**
  Previously, the heartbeat writer would attempt a DB write every 5 seconds
  regardless of lock state, contributing to contention during overflow
  recovery. The heartbeat write is now skipped when the connection is in an
  error state.

## [0.40.0] - 2026-12-15

### Fixed

- **Overflow rescan stall: priority queue ensures rescan runs before pending
  modify events.** The v0.39.0 "skip-modify-when-rescan-pending" approach
  fixed the queue-backup problem but introduced a new one: since modify
  events were skipped during the overflow window, the subsequent rescan had
  to re-index all files whose events were missed. On projects with 150+
  active tracks writing ~5 files/sec, the skip window accumulates 200–1500
  stale files; re-indexing each via `surface()` takes 2–15 seconds total —
  still exceeding the 120s canary window under sustained load. The fix
  replaces `queue.Queue` with `queue.PriorityQueue`. Rescan and sentinel
  events get priority 0; modify/delete/subtree_delete get priority 1. When
  a rescan is scheduled, it immediately jumps to the front of the queue and
  runs within seconds of the overflow signal, using the mtime cache to skip
  files already indexed by the writer loop. Modify events that arrive while
  the rescan is pending are processed normally afterward — most are fast
  no-ops (mtime unchanged since the rescan ran). The
  skip-modify-when-rescan-pending mechanism is removed entirely.

## [0.39.0] - 2026-12-15

### Fixed

- **Overflow rescan stall: modify/delete events queued ahead of rescan
  are now skipped when a rescan is pending.** On projects with 150+ active
  tracks, the kernel inotify queue overflows continuously. Each overflow
  signals the watcher to run a `surface()` rescan after a 10s backoff.
  During those 10s, hundreds of `("modify", path)` items accumulate in the
  write queue ahead of the `("rescan", "")` item. The single-threaded writer
  loop processed them in order — running `reindex_file()` for each — which
  kept the queue backed up for 2+ minutes, causing the rescan to execute
  well past the 120s canary-index window. The writer loop now skips
  `modify`, `delete`, and `subtree_delete` events when `_rescan_pending`
  is `True`; the upcoming rescan covers all pending changes. Canary files
  written during a continuous overflow flood are indexed within seconds of
  the rescan firing rather than minutes later.

- **Overflow log message now only printed when a rescan is actually
  scheduled.** Previously, `_on_overflow()` logged "scheduling rescan"
  for every overflow signal including suppressed ones (22 entries for a
  burst of 22 overflows). The log message is now printed only after
  confirming a timer was just started (the leading-edge case), so the
  log count equals the number of actual rescans scheduled.

## [0.38.0] - 2026-12-15

### Fixed

- **Overflow rescan stall: watcher no longer contaminates mtime cache with
  date-string timestamps.** `upsert_file()` previously used `_now()` (a
  date-string like `"2026-12-15 04:23:11"`) for `scry__file.last_modified`.
  The mtime-skip optimizer in `surface()` loads `last_modified` via
  `float(r["last_modified"])`, which raises `ValueError` on date strings —
  silently skipping them and leaving those files out of the mtime cache.
  On the next overflow rescan, every watcher-processed file was therefore
  re-indexed even when its content was unchanged. On projects with 150+
  active tracks the watcher processes hundreds of new files per minute,
  recontaminating the mtime cache fast enough that every overflow rescan
  took 10+ minutes regardless of the v0.37.0 mtime-stub optimization.
  `upsert_file()` now stores `str(abs_path.stat().st_mtime)` (a float
  string parseable by `float()`) for `last_modified`. Both surface() and
  the watcher now write float mtimes consistently, so the mtime cache is
  populated correctly and overflow rescans skip unchanged files in both
  code paths. After an overflow rescan, subsequent rescans complete in
  seconds rather than minutes.

## [0.37.0] - 2026-12-15

### Fixed

- **Overflow rescan stall: mtime stubs for excluded files eliminate
  5-minute rescan cycles.** `surface()` previously only cached mtimes in
  `scry__file` for files whose bodies were indexed (body-FTS files).
  Files excluded from body indexing — inbox messages, followup files,
  timestamps, lock files, and other operational artifacts — had no
  `scry__file` row, so `mtime_cache.get(rel)` returned `None` on every
  rescan, causing the full content of those ~27K files to be re-read and
  re-parsed on every overflow rescan even when their content was unchanged.
  On projects with 150+ tracks each writing ~10 files per minute, this
  caused overflow rescans to take 5+ minutes. `surface()` now uses
  `INSERT INTO scry__file ... ON CONFLICT DO UPDATE` to write a mtime-only
  stub row for every scanned file; subsequent rescans skip unchanged files
  via the mtime cache regardless of whether they are body-indexed or not.
  After the first rescan, repeated overflow rescans complete in seconds
  rather than minutes, keeping the index live during sustained flooding.

## [0.36.1] - 2026-12-15

### Fixed

- **Sustained-flood overflow: leading rate-limit replaces trailing debounce.**
  v0.36.0's `_on_overflow()` reset the backoff timer on every overflow
  signal, which deferred the rescan indefinitely when overflows arrived
  continuously (e.g. 150+ tracks writing every minute). Changed to a
  leading-edge rate-limiter: the FIRST signal in a window schedules the
  rescan after backoff_s; subsequent signals during that window are
  suppressed without resetting the deadline. The rescan fires every
  ~backoff_s even under sustained flooding.

## [0.36.0] - 2026-12-15

### Fixed

- **inotify overflow cascade prevention (watchdog ≥7.0).** On watchdog 7.x,
  `IN_Q_OVERFLOW` triggers `InotifyWatchGroup.on_queue_overflow()` on every
  watched path, each of which calls `_add_all_callbacks()` to re-register
  watches on all subdirectories. With 25+ watched paths the re-registration
  itself generates thousands of inotify events that immediately refill the
  kernel queue, creating an infinite overflow→reconcile→overflow loop that
  starves the event-delivery thread and prevents the write queue from
  receiving any new events. scry-mcp now replaces `on_queue_overflow()` with
  a no-op at module import time, stopping the cascade. The monkeypatch is
  guarded with `try/except (ImportError, AttributeError)` and skips silently
  on watchdog < 7.0, Windows, and macOS.

- **`_Handler.on_events_lost()` (watchdog ≥7.0).** watchdog 7.x dispatches
  `EventsLostEvent` to registered handlers after each overflow. Added
  `on_events_lost()` to `_Handler` so the recovery path (`_on_overflow()`)
  fires correctly even when `on_error()` is not called (depends on watchdog
  version and emitter type).

## [0.35.0] - 2026-12-15

### Fixed

- **inotify overflow recovery.** `ScryWatcher._on_overflow()` now schedules
  a coalesced `surface()` rescan after a configurable backoff (default 10 s)
  whenever the kernel inotify queue overflows. Multiple overflow signals
  within the backoff window are debounced into one rescan via a timer reset.
  `_schedule_rescan()`'s `_rescan_pending` flag prevents stacking. The
  watcher resumes indexing correctly after a flood rather than stalling.

- **Overflow filter runs in Python, not in kernel.** `exclude_filenames`
  (v0.34.0) filters events after watchdog has already read them from the
  kernel queue. The kernel still queues one event per write to files in
  watched directories, so the kernel queue can still fill. `_on_overflow()`
  ensures recovery works on any project without depending on `exclude_filenames`
  being configured.

### Added

- **`ScryWatcher._on_overflow()`** — public API for triggering overflow
  recovery (also called by watchdog's `on_error` handler). Increments
  `_overflow_count`, logs the event, and schedules a backoff-delayed rescan.
- **`ScryWatcher.overflow_backoff_s`** — constructor parameter (default 10 s).
  Set to a small value (e.g. 0.3 s) in tests for speed.
- **`on_error` in `_Handler`** — wires watchdog emitter errors to `_on_overflow()`.
- **Overflow + rescan logging** — daemon log now records each overflow event
  (`inotify overflow #N detected`) and each rescan completion
  (`rescan complete (after N overflow event(s))`).
- **3 new tests** in `TestOverflowRecovery`:
  - Recovery rescan indexes a missed file after simulated overflow.
  - 5 rapid overflow signals produce at most one pending rescan.
  - 200 unmarked events before a marked file: marker is indexed.

### Tuning note

On Linux, `fs.inotify.max_queued_events` defaults to 16 384. Projects with
many concurrent writers (e.g. 150+ agent tracks each writing operational
files every minute) can exhaust this. If overflow recovery rescans run
frequently, consider raising the limit:

```
echo fs.inotify.max_queued_events=524288 | sudo tee /etc/sysctl.d/99-inotify.conf
sudo sysctl -p
```

This is optional tuning; `_on_overflow()` handles the recovery path without it.

## [0.34.0] - 2026-12-15

### Fixed

- **Persistent inotify overflow on multi-agent projects.** On projects with
  150+ active tracks (reflection), the dispatch cycle writes small operational
  files to 150+ track directories every minute. This floods the kernel inotify
  queue (default 16 384 events), causing watchdog to reconcile all 25+ watched
  paths — a reconciliation that takes longer than the queue refills, creating
  a perpetual overflow feedback loop. `[watch] exclude_filenames` in
  `config.toml` lets projects list these high-frequency filenames. Matching
  files are skipped in Python before reaching the write queue, reducing
  per-event cost and preventing the overflow threshold from being reached on
  the reflection project.

### Added

- **`ScryWatcher._exclude_filenames`** — `frozenset` of filenames to silently
  ignore, loaded from `[watch] exclude_filenames` in `config.toml`. An empty
  set by default; affects no existing behavior unless configured.
- **`TestExcludeFilenames`** test class — 2 tests covering exclusion behavior
  and default-empty invariant.

## [0.33.0] - 2026-12-15

### Fixed

- **Perpetual-rescan stall.** v0.30.0 triggered a full `surface()` rescan
  when the write queue hit 256 items. On large projects, that rescan took
  ~15 min; queued events accumulated during the scan and immediately
  re-triggered the threshold on completion. The queue now drains normally
  without an overflow-to-rescan shortcut. Kernel-level `IN_Q_OVERFLOW`
  recovery was not addressed in this release (see v0.35.0).

## [0.32.0] - 2026-12-15

### Fixed

- **Index freshness regression.** `scry_db_health` reported `ok` even when
  the index was stale. Additional freshness checks and SQL guard tightening
  reduce false-positive health reports.
- **Early socket bind.** Daemon socket is bound before migrations run so
  the MCP client's 30 s handshake timeout starts after the socket is
  reachable, not before.

## [0.31.0] - 2026-12-14

### Fixed

- **`on_moved` missing exclusion gate.** `_Handler.on_moved()` lacked the
  `_excluded()` check present on `on_modified` and `on_created`. Symlink-
  target paths (e.g. real paths under `agent/projects/scry → /mnt/ext/scry`)
  bypassed exclusion and flooded the writer with `ValueError: not in subpath`
  errors. Added `_excluded()` checks for both `src_path` and `dest_path`.

## [0.30.0] - 2026-12-14

### Fixed

- **Duplicate daemon spawn race (TOCTOU).** `connect_or_spawn` now
  acquires a per-project `daemon.spawn.lock` (flock LOCK_EX) before
  spawning, then re-pings the socket before actually spawning. This
  closes the window where two callers could both fail the initial ping
  and both fork a daemon. The lock is released before the caller
  returns so normal operation is unaffected.

- **Watcher drops bulk-edit events (WAL write contention).** The old
  `_process_modify` / `_process_delete` paths opened a fresh
  `get_db()` per debounced callback. Under bulk edits (157 files
  modified in ~1 second), 157 write connections competed for the WAL
  write lock and silently dropped events on `OperationalError`. Fixed
  by routing all writes through a serial `_writer_loop` thread that
  holds one persistent connection and drains a `queue.Queue`. Bulk
  events never contend because they never hold multiple connections at
  once.

- **Overflow guard.** When the write queue reaches
  `OVERFLOW_QUEUE_THRESHOLD` (256) pending events, `_enqueue_modify`
  discards further individual events and schedules a full `surface()`
  rescan instead. This bounds worst-case memory growth and ensures
  nothing is missed under extreme write bursts.

- **Test daemon leak.** `test_server_handshake.py` spawned an MCP
  server which background-spawned a daemon; the daemon outlived the
  test process and held the `daemon.lock` for the fixture's project
  dir, causing later tests to fail. Fixed by adding
  `_kill_project_daemon(project)` calls in both test `finally` blocks.

- **`__version__` stale.** `src/scry/__init__.py` was behind
  `pyproject.toml`; now both report `0.30.0`.

### Added

- **`ScryWatcher.flush()`.** Calls `_write_queue.join()` — blocks the
  caller until all queued write events have been processed. Useful
  for tests and for callers that need consistency guarantees after a
  batch of `_enqueue_modify` calls.

- **5 new tests** covering:
  - `TestSpawnRace.test_concurrent_connect_or_spawn_one_daemon` — 8
    concurrent threads all get the same daemon PID.
  - `TestSerialWriterQueue.test_bulk_modify_all_indexed` — 100
    simultaneous enqueues + flush → all 100 indexed.
  - `TestSerialWriterQueue.test_flush_waits_for_writer` — flush
    blocks until write is committed.
  - `TestOverflowRescan.test_overflow_schedules_rescan` — enqueue
    past threshold → `_rescan_pending` is True.

## [0.29.0] - 2026-12-14

### Added

- **Link auto-fixer (CAS write).** `scry.service.link_fixer` implements
  compare-and-swap rewrites for stale tracked Markdown links.

  - `fix_links(conn, project_root, paths)` — called explicitly (CLI or
    agent); resolves symlinks via `realpath`, reads original bytes and
    hashes them, writes a temp file in the same directory, re-hashes the
    original before replacing, and calls `os.replace` only when the hash
    still matches. File mode is preserved. Skips dangling (target ID not
    in the index) and ambiguous (target ID in multiple files) links.

  - `should_auto_fix(rel_path, abs_path, lf_cfg)` — scope guard for
    watcher auto mode. Always excludes `**/reports/**`,
    `**/.instances/**`, and git worktrees regardless of scope config.

  - `check_inbound_links_for_moved_doc(conn, moved_id, project_root,
    lf_cfg)` — Trigger 2: when `upsert_doc` detects a path change for
    an existing scry ID, queries `scry__link` for every file that links
    to that ID and re-checks (or rewrites in auto mode) those inbound
    links.

  - `link_fix_mode = "auto"` opt-in for the watcher. Default remains
    `"lint"`. Auto mode rewrites stale links in-place using the CAS
    write path; excluded paths (reports, .instances, git worktrees)
    are never touched in auto mode.

  - `link_rewritten` warning written to `scry__warning` when auto mode
    rewrites a link; carries file, line, old target, new target.

- **`scry links fix [PATH...]` CLI command.** Applies the same CAS
  write path as the auto-mode watcher on demand. Accepts an optional
  list of relative paths; when omitted, fixes the entire project.
  Prints one `FIXED` line per rewritten link (file:line, old → new)
  and a summary of fixed / skipped-hash / skipped-dangling /
  skipped-ambiguous counts.

- **Trigger 2 in `reindex_file`.** `upsert_doc` now returns
  `str | None` — the old path when a genuine doc move is detected.
  `reindex_file` collects these and calls
  `check_inbound_links_for_moved_doc` for each moved ID after the
  normal link check pass.

- **9 tests** covering: move-and-fix rewrites all inbound links; CAS
  hash-mismatch drops the write; symlinked source stays a symlink; auto
  mode excludes `reports/**`; dangling links skipped; ambiguous links
  skipped; `scry links check` writes nothing; Trigger 2 rechecks on
  move.

## [0.28.0] - 2026-12-14

### Added

- **Watcher staleness alarm.** A stopped watcher (daemon alive but no
  longer indexing) is now detectable within minutes rather than hours.

  - `DaemonServer` starts a background `_HeartbeatThread` that writes
    `.scry/runtime/watcher_heartbeat` with an ISO-8601 UTC timestamp
    every 30 seconds.  The thread uses `threading.Event` for immediate
    stop on shutdown.

  - `scry_db_health` gains three new fields:
    `watcher_alive_at` (ISO-8601 UTC string of the last heartbeat, or
    null), `watcher_age_secs` (seconds since alive_at, or null), and
    `watcher_status` ("ok" | "stale" | "absent").  When
    `watcher_status == "stale"` (heartbeat > 120 s old) and the DB is
    otherwise healthy, `status` is promoted to `"stale"` with a
    remediation message.  `"stale"` is a new status value — do NOT
    quarantine on stale (it is not corruption).

  - `scry_sql` and `scry_grep` check the heartbeat file and add a
    `_scry_index_warning` field to their responses when the watcher is
    stale.  This is advisory only; `results` / `row_count` / `hits` are
    unaffected.

  - New shared helper `scry.tools._staleness` with
    `read_watcher_heartbeat()`, `watcher_status_fields()`, and
    `build_stale_warning()`.

  - New config helper `get_heartbeat_path()` returns
    `.scry/runtime/watcher_heartbeat`.

  - 22 new tests in `tests/test_staleness.py` covering all new
    code paths.

## [0.27.0] - 2026-12-14

### Fixed

- **Daemon hang: watcher stops indexing after initial catch-up scan.**
  `_schedule_for_symlink` was creating one `Observer` per linked project
  (`agent/projects/*`). Each Observer starts its own inotify instance and
  spawns a recursive `inotify_add_watch` walk. With 20+ linked projects
  the system-wide inotify watch pool is exhausted; watchdog's emitter
  threads silently die, all file-change events stop arriving, and the
  daemon stays alive but never indexes another file.

  Fix: removed per-symlink Observer creation. All watched paths are now
  scheduled via `self._observer.schedule()` on the **single** main
  Observer, sharing one inotify fd. This eliminates the inotify instance
  explosion and uses the system's watch budget far more efficiently.
  `ScryWatcher._symlink_observers` → `_symlink_watches` (tracks
  `watchdog.Watch` objects instead of `Observer` instances).

- **Daemon corruption on SIGTERM: page 1 overwritten with table-leaf data.**
  Two races caused `project.db` to be left in an unreadable state after
  `kill -15`:

  1. `_write_conn` was opened without `check_same_thread=False`. Handler
     threads calling `surface()` / `sink()` via the socket raised
     `ProgrammingError` on first execute, and the exception propagated to
     Python's cleanup path in an inconsistent state.

  2. `_handle_signal` called `sys.exit(0)` after `stop()`. `sys.exit`
     raises `SystemExit` which triggers Python's interpreter-teardown
     sequence: atexit handlers, GC finalizers, and module-level cleanup.
     These triggered extra WAL checkpoints after `stop()` had already
     closed `_write_conn`, racing against still-running daemon watcher
     threads that held open write transactions.

  Fixes:
  - `get_db()` now passes `check_same_thread=False`. All multi-threaded
    callers that share a connection must serialise access themselves.
  - `DaemonServer` gains `_write_lock` (threading.Lock) which all
    handler threads acquire before calling `surface()` or `sink()`.
  - `stop()` drains active handler threads (5 s window) before touching
    `_write_conn`, then checkpoints with `PRAGMA wal_checkpoint(RESTART)`
    before closing the connection.
  - `_handle_signal` now calls `os._exit(0)` instead of `sys.exit(0)`,
    terminating immediately after `stop()` completes without entering
    Python's teardown path.

- **Leaked test daemons from fixture teardown.** Tests that spawn a daemon
  subprocess now send SIGTERM and call `proc.wait()` in `finally`; the
  subprocess fixture was previously orphaned when test assertions raised.

### Added

- Regression test `TestSigtermNoDatabaseCorruption`: sends SIGTERM to a
  running daemon and asserts `PRAGMA integrity_check` returns "ok"
  afterwards.
- Regression test `TestConcurrentHandlers`: fires four simultaneous
  `surface()` requests via the socket and asserts all return `ok=True`
  (would have raised `ProgrammingError check_same_thread` before the fix).

284/284 tests pass.

## [0.26.0] - 2026-12-13

### Added

- **Markdown link detection (lint mode).** scry now extracts tracked
  Markdown inline links — links whose text is a scry entry ID such as
  `[spec.foo~1a2b3c4d](../spec/spec.foo~1a2b3c4d.md)` — and records
  them in a new `scry__link` reverse-lookup table. On every file index
  (watcher Trigger 1) scry checks those links against the index and
  writes `scry__warning` rows for three new warning kinds:

  - `stale_link` — link target path is out of date (the entry has
    moved)
  - `dangling_link` — link text names an ID not in the index
  - `ambiguous_link` — two or more entries share the target ID

  Links inside fenced code blocks and inline code spans are excluded.
  Warning rows are cleared and re-written on each re-index; removing a
  linked file clears its rows automatically.

- **`scry links check [PATH...]` CLI command.** Dry-run link check:
  prints findings and exits non-zero if any. Writes nothing to the DB.
  Without `PATH` arguments, checks all links recorded in `scry__link`.
  With one or more project-root-relative paths, extracts and checks
  links from those files only. Suitable for CI and pre-commit hooks.

- **`link_fix_mode` config key.** `.scry/config.toml` now accepts
  `link_fix_mode = "off" | "lint" | "auto"` (default `"lint"`) under
  a `[link_fix]` table or as a top-level key. `"off"` disables link
  checking entirely. `"auto"` is accepted and stored but behaves as
  `"lint"` in this release (auto-rewriting comes in a later release).
  `[scope.link_fix]` include/exclude globs are parsed (not yet enforced
  in this release). A bad config value records a
  `link_fix_config_error` warning and falls back to `"lint"`.

- **`scry__link` table** (migration applied automatically on startup).
  Schema: `source_path, target_id, raw_target, link_text, line_no,
  updated_at`, with a `UNIQUE(source_path, target_id, raw_target)`
  constraint. Indexed on `target_id` for efficient reverse lookup.

- **Windows `_pid_alive` fix.** `os.kill(pid, 0)` raises
  `SystemError` (WinError 87) on some Python 3.11 / Windows builds.
  The watcher's liveness probe now uses `OpenProcess` /
  `GetExitCodeProcess` via ctypes on Windows and falls back to the
  POSIX `os.kill` path on non-Windows platforms. Credit and thanks to
  `fiskema-cpu` for the original report and patch (PR #1, 2026-06-16).

## [0.25.0] - 2026-12-13

### Changed

- **scry-spec version bumped to 1.3.0.** `SCRY_SPEC_VERSION` is now
  `"1.3.0"`. The only spec change is that the kind segment in a marker
  ID may now contain hyphens (`[a-z]+(-[a-z]+)*`), so IDs like
  `deliverable-plan.foo~abcd1234` are valid when `kind:
  deliverable-plan` matches. scry-mcp preserves unknown kinds as-is
  (FR8) — no BASELINE_KINDs were added in this release.

- **`scry-parse>=1.3.0` minimum.** scry-parse 1.3.0 ships the hyphenated
  kind-segment grammar and enforces id-kind-segment/kind-field agreement
  in `validate_marker`. **Important for callers of `validate_marker`:**
  if your project has markers where the id kind-segment does not match
  the `kind` field (e.g. `id: lesson.foo~…` with `kind: pattern`),
  `validate_marker` will now return `valid=False` with an explicit error.
  scry-mcp does **not** call `validate_marker` on the indexing path, so
  those markers continue to be indexed without error after this upgrade.

### Added

- End-to-end test for hyphenated kind IDs
  (`test_hyphenated_kind_indexed_end_to_end` in `tests/test_surface.py`).
  Verifies that a marker with `kind: deliverable-plan` and id
  `deliverable-plan.foo~abcd1234` is parsed, written to `scry__doc`, and
  queryable after a `surface()` call.

## [0.24.0] - 2026-12-13

### Added

- **`scry init` writes `.scry/SCRY.md`.** Every `scry init` run now
  generates `.scry/SCRY.md` from the canonical operating-discipline text.
  The file is regenerated on each run so a fresh clone can restore it
  without any extra step (run `scry init` to get it back). The file is
  committable — the local `.gitignore` only excludes `data/` and
  `runtime/`.

- **`scry init --yes` / `scry init -y` appends `@.scry/SCRY.md` to
  `CLAUDE.md`.** When `CLAUDE.md` is present and `--yes` is passed,
  `scry init` appends the include line automatically. Without `--yes`,
  if running in an interactive terminal, `scry init` asks before
  appending. Without `--yes` and not in a terminal (CI), it prints
  instructions and skips.

- **`src/scry/discipline.py`** — new module exporting `SCRY_MD: str`,
  the canonical operating-discipline text. Contains a quick-start
  checklist at the top (orient with scry_sql, scry for lessons, mint
  markers), plus the full Scry as memory substrate, Marker fields are
  ranking, and Where agent docs go sections.

## [0.23.0] - 2026-12-12

### Added

- **Shared daemon (A1+C4).** A single `scry serve-daemon` process
  per project holds `fcntl.flock(LOCK_EX|LOCK_NB)` on
  `.scry/runtime/daemon.lock`. Multiple `scry serve` (MCP) processes
  connect to the daemon via `.scry/runtime/daemon.sock` and share
  one write connection. The flock is kernel-released on process death
  — no stale lock after `kill -9`.

- **Catch-up scan on daemon start (FR12).** Before accepting client
  connections, the daemon runs a full `surface()` pass to index any
  files changed while it was down.

- **C4: watcher cutover.** `ScryWatcher` is now owned exclusively by
  the daemon. MCP server processes no longer start their own watcher
  — they call `connect_or_spawn()` which spawns the daemon (and its
  watcher) if not already running.

- **Direct reads (A2 §2.3).** MCP clients open `project.db` read-only
  in WAL mode directly (`get_db_readonly()`). Write operations (surface,
  sink) are routed to the daemon via the Unix socket.

- **`scry daemon start/stop/ping` CLI.** New subcommands for daemon
  lifecycle management.

- **`SCRY_PROJECT_ROOT` env override.** `get_project_root()` now
  honours this env var so the daemon subprocess can be pointed at the
  right project without filesystem traversal.

236/236 tests pass (230 existing + 6 new daemon acceptance tests).

## [0.22.2] - 2026-12-11

### Added

- **`body_mode` config, `.scryignore`, per-marker scopes.**

## [0.22.1] - 2026-12-11

### Changed

- **Batch commits in `surface`.** `surface()` now commits after every
  `batch_size` files processed (default 50) instead of after every file.
  Reduces fsync calls by ~98% on a cold walk of 28,600 files. The watcher
  still commits per file (uses `reindex_file` default `_commit=True`).
  Set `batch_size=1` to restore per-file commit behaviour.

- **`scry-parse>=1.2.2` dependency.** Picks up `CSafeLoader` for YAML
  parsing (3–5× faster frontmatter parse when libyaml is available).

- **`__version__` in `__init__.py` synced with `pyproject.toml`.** Was
  stale at "0.21.6".

211/211 tests pass.

## [0.22.0] - 2026-12-11

### Added

- **FTS probe in `scry_db_health`.** After `PRAGMA integrity_check`
  returns "ok", the tool now queries each of the six FTS virtual tables
  (`scry__doc_fts`, `scry__doc_tag_fts`, `scry__doc_seeded_question_fts`,
  `scry__anchor_fts`, `scry__bind_fts`, `scry__file_fts`) to detect vtable
  constructor failures that `integrity_check` does not cover. A vtable
  failure sets `status="corrupt"` and populates two new response fields:
  `fts_probe` ("ok" | "failed" | null) and `fts_probe_error`
  ("table_name: error"). The error message includes a hint to run
  `scry repair --fts` or `scry_repair_fts`. On a fresh/unmigrated DB
  "no such table" is treated as benign (not corrupt). Existing status
  semantics and all prior fields are unchanged.

- **`scry repair --fts` CLI subcommand.** Rebuilds all FTS tables from
  their source content tables. External-content tables
  (`scry__doc_fts`, `scry__anchor_fts`, `scry__bind_fts`,
  `scry__file_fts`) are rebuilt via the FTS5 `'rebuild'` command.
  Standalone tables (`scry__doc_tag_fts`,
  `scry__doc_seeded_question_fts`) are repopulated via DELETE + re-INSERT
  from their source join tables. Runs `PRAGMA integrity_check` first and
  exits with an error if the main tables are corrupt (use
  `scry surface --rebuild` in that case). Output is JSON.

- **`scry_repair_fts` MCP tool.** Async MCP wrapper around
  `scry repair --fts`. Registered in both `inline` and `off` marker
  modes. Returns JSON with `ok`, `error`, and `rebuilt` fields.

209/209 tests pass.

## [0.21.6] - 2026-12-09

### Added

- **Schema-aware error hints in `scry_sql`.** When a query references a
  column that does not exist on `scry__doc`, the error response now
  includes a targeted hint. Querying `tags` returns a note that tags
  live in `scry__doc_tag` with a ready-to-copy join example. Querying
  `seeded_questions` returns a note pointing to
  `scry__doc_seeded_question`. Other missing columns receive a generic
  schema-reference hint.

- **Tag join and FTS examples in `scry_sql` tool description.** The tool
  description now carries an `IMPORTANT` note that `scry__doc` has no
  `tags` or `seeded_questions` columns, two ready-to-copy `scry__doc_tag`
  join examples (filter-by-tag and group_concat), and an FTS example
  using `scry__doc_fts`.

- **Schema note in MCP server instructions.** The `scry` server
  instructions block now includes a compact schema note: no `tags` column
  on `scry__doc`, tags via `scry__doc_tag` join, seeded questions via
  `scry__doc_seeded_question`, with inline examples for both tag-filter
  and FTS queries.

198/198 tests pass.

## [0.21.5] - 2026-12-09

### Added

- **Atomic swap-file surface rebuild (`--rebuild` / `rebuild=True`).** A
  new mode for `surface()` builds the replacement DB at `project.db.new`,
  checkpoints the WAL, removes WAL/SHM sidecars, then atomically swaps it
  into place with `os.replace()`. The live `project.db` is never locked
  during the build — the MCP server and watcher continue operating
  unimpeded. `server.py` gains a `_rebuild_flag_watcher()` background
  thread that polls `project.db.rebuild_flag` every 2 s and logs when a
  swap is detected. 198/198 tests pass.

## [0.21.4] - 2026-12-09

### Changed

- **Mtime skip in `surface()` — unchanged files no longer incur a read,
  parse, or DB write.** `os.stat().st_mtime` is compared against
  `scry__file.last_modified` before any I/O; files whose mtime is
  unchanged are skipped entirely. Bug fixed: `last_modified` is stored as
  `TEXT` (SQLite affinity), so raw `float` precision was silently truncated
  on round-trip; mtime is now stored as `str(mtime)` to preserve full
  precision. 193/193 tests pass.

## [0.21.3] - 2026-12-09

### Changed

- **Exclude runtime paths from body FTS indexing.** `agent/reports`,
  `inbox`, `followup`, `.consumed`, and `.completed` path segments are
  added to `_FILE_EXCLUDED_PATH_SEGMENTS`. Removes approximately 43 MB
  (~18%) of `scry__file` storage and ~15 000 write transactions per
  `surface()` call on a live reflection checkout. 189/189 tests pass.

## [0.21.2] - 2026-12-08

### Fixed

- **Background startup — migrations and watcher no longer block
  `mcp.run()`.** Under burst wake load, `run_migrations()` holds a
  30-second SQLite exclusive lock (DDL `executescript`) that raced
  with Claude Code's 30-second MCP connect timeout, causing "scry:
  failed" on startup for 20–30% of wakes. `run_migrations()` and
  `ScryWatcher.start()` now run in a background daemon thread so the
  MCP handshake succeeds immediately. For already-healthy DBs the
  background work completes in milliseconds; for fresh installs or
  contended DBs the MCP server stays reachable instead of timing
  out. 189/189 tests pass.

## [0.21.1] - 2026-09-21

### Changed

- **Bump scry-parse to `>=1.2.1`** to pull in two conformance fixes
  for scry-spec v1.2.0: `kind: goal` now recognized as a baseline kind
  (no spurious "not in baseline kinds" warning), and INV-GOAL-COMPLETION
  enforced (`status: met` on `kind: goal` yields `valid=False` +
  explicit error). No scry-mcp code changes — the validator fix is in
  scry-parse. 189/189 tests pass.

## [0.20.1] - 2026-09-10

### Fixed

- **Lock file now resolves against the watcher's `project_root`.**
  `ScryWatcher` built its `LockFile` from `get_lock_path()` with no
  argument, which falls back to the ambient project root
  (`get_project_root()`) instead of the `project_root` the watcher was
  constructed with. When scry was pointed at an explicit project, it
  locked the wrong project's `.scry/runtime/lock` — so primary
  election could fail against an unrelated lock holder and the cold
  scan would be skipped, leaving the index empty.
- **Pin `mcp<2.0`.** Fresh installs resolved `mcp==2.0.0`, which
  restructured the package and dropped `mcp.server.fastmcp`, crashing
  the server on boot with `ModuleNotFoundError`. The repo lockfile
  pinned 1.27.0 so tests passed, masking the drift. Constrained to the
  1.x line that provides FastMCP.

## [0.20.0] - 2026-08-24

### Added

- **`marker_mode = "off"`.** A third marker mode alongside `inline`
  and `sidecar`. In off mode scry reads and writes no `@scry.*`
  markers and registers only `scry_grep`, `scry_surface`, and
  `scry_db_health` — turning scry into a fast full-text file search
  over indexed file bodies. Server instructions drop the D1–D5
  marker discipline for a minimal grep-oriented set. Point scry at
  any project by creating `.scry/config.toml` with
  `marker_mode = "off"`; no marker adoption required. File-body
  indexing was already unconditional, so `scry_grep` works with no
  pipeline changes.
- **`marker_mode = "inline" | "sidecar"` config.** Read from
  `.scry/config.toml`. Sidecar mode stores markers in `agent/scry/`
  sidecar files (with `extras.source` pointing at the described
  file) to keep source files clean; mint suggests the sidecar path
  and placement guidance accordingly. Server instructions branch D3
  per mode.

### Changed

- **Storage relocated to `.scry/`.** The DB, lock file, config, and
  project-local scripts now live under `.scry/` at the project root
  instead of `agent/drivers/@<ns>/scry/`. This decouples scry from
  ACP's `agent/` scaffold — scry can now run on any project.
  `get_project_root` walks for `.scry/` (falling back to cwd);
  `get_namespace` and `get_driver_dir` are removed in favor of flat
  path helpers (`get_scry_dir`, `get_scripts_dir`). `scry init`
  scaffolds `.scry/{data,runtime,scripts}/` and a `.scry/.gitignore`;
  the `--namespace` flag is gone.
- **`.scry/.gitignore` written on server boot** (not just `scry init`),
  keeping the rebuildable cache (`data/`, `runtime/`) out of git even
  when scry is pointed at a project that never ran `scry init`.
  `config.toml` and `scripts/` remain committable.

### Fixed

- **`scry_surface(force=true)` now prunes orphaned file-body rows.**
  Previously reconciliation only touched the `scry__doc` layer, so a
  file deleted from disk left its `scry__file` / `scry__file_fts` row
  in place and `scry_grep` kept returning the phantom hit — even after
  a forced rescan. This was especially visible in marker-off mode,
  where there are no docs to reconcile at all. `force=true` now hard-
  deletes body rows whose path is absent from disk (scope-aware) and
  reports the count in a new `body_pruned` field. The content-backed
  FTS index is pruned automatically via its DELETE trigger.

### Migration

- The DB is a pure cache, so no data migration is required — existing
  projects rebuild the index at the new `.scry/data/project.db` path
  on next startup. The old `agent/drivers/@<ns>/scry/` storage is
  orphaned and can be deleted manually.

## [0.19.0] - 2026-05-22

### Added

- **scry-spec v1.2.0 — `kind: goal` + `satisfies` predicate.** Adds
  `goal` to the recognized baseline kinds (UI-hint only — unknown
  kinds were already preserved as-is per FR8). Adds the `satisfies`
  typed-edge predicate (parallel to `depends_on` / `implements` /
  `supersedes`) and surfaces it in `scry__rel`. `DocMarker` gains a
  `satisfies: list[str]` field; the parser adapter reads it via
  `getattr(e, "satisfies", None)` so older scry-parse builds (no
  attribute) coerce cleanly to `[]`. End-to-end activation lands
  when scry-parse 1.2.0 ships the field; until then, in-band
  `satisfies` markers are inert at the parser layer but the
  backend rel-writer + predicate enum + `scry_sql` schema
  description are ready. See the scry-spec v1.2.0 broadcast
  (`scry-spec` commit `faf4767`, tag `v1.2.0`).
- `SUPPORTED_PREDICATES` (`scry.service.relationship`) now includes
  `"satisfies"`. `add_relationship` accepts it; cycle detection
  remains scoped to `depends_on` (satisfies is acyclic by
  semantics).

### Notes

- INV-GOAL-COMPLETION write-time enforcement (rejecting hand-edited
  `status: met` on `kind: goal` markers) is **not** included in this
  release. Non-validating ingestion preserves the field as-is per
  FR8. Deferred to a future release pending the v1.3+ candidate
  enforcement design.

## [0.18.1] - 2026-05-21

### Added

- **`scry_db_health` MCP tool** — sqlite integrity probe that
  distinguishes corruption from transient lock contention. Returns
  `status` ∈ {`ok`, `corrupt`, `locked`} along with `integrity`
  (`PRAGMA integrity_check` result), `doc_count`, and structured error
  fields. Designed for substrate code (e.g. reflection's `wake.py`
  auto-restore loop) that previously inlined `sqlite3.connect(...,
  timeout=2)` and conflated `SQLITE_BUSY` with on-disk corruption,
  causing healthy DBs to be quarantined under concurrent-wake load.
  Uses the same WAL + `busy_timeout=30000` connection primitives as
  every other scry-mcp tool, so the probe sees the DB as scry-mcp
  itself does. See `report.scry-corruption-diagnostic-prevention~876104b1`
  for the failure mode this closes.
- **`tests/test_db_health.py`** — 8 new tests covering: healthy
  migrated DB with and without rows; fresh-and-unmigrated DB
  (`status=ok`, `doc_count=null`, `doc_count_error` populated);
  hard corruption (garbage file header); synthetic non-`ok`
  `integrity_check` result; and lock/`SQLITE_IOERR` paths at both
  connect time and pragma time — both of which MUST report
  `status="locked"`, never `status="corrupt"`.

## [0.18.0] - 2026-05-21

### Added

- **MCP `instructions` field now carries the scry-spec v1.1.2
  Recommended Operating Discipline** (Canonical Minimal Form).
  `SERVER_INSTRUCTIONS` in `src/scry/server.py` was previously a
  five-line mechanical server description; it now leads with the
  five named operating disciplines (D1 orient-first, D2
  lesson-search-on-failure, D3 mark-every-artifact, D4
  author-fields-for-queries, D5 bind-implementations-to-targets)
  verbatim from scry-spec v1.1.2, followed by a "Mechanical notes"
  paragraph that preserves the prior content (SQL surface, mint
  discipline, watcher behavior). Consumer projects that previously
  duplicated scry-usage guidance in their own CLAUDE.md / wake.md
  may now trim those blocks to a pointer; the operating discipline
  travels with the MCP server.
- **`test_server_instructions_carry_canonical_minimal_form`** —
  unit assertion that `SERVER_INSTRUCTIONS` contains each of the
  named disciplines `D1.`, `D2.`, `D3.`, `D4.`, `D5.` and the
  spec-pointer line. Catches regression on the embedded text
  without coupling to exact wording.
- **`test_mcp_initialize_returns_canonical_minimal_form_instructions`** —
  handshake-level assertion that the `instructions` field returned
  by the MCP `initialize` response carries `D1.` through `D5.`
  Catches regression at the wire surface, not just the constant.

### Changed

- **`scry-spec` floor implicit at 1.1.2** for the operating-discipline
  text. (No `pyproject.toml` dependency change — the spec is text the
  server embeds, not a Python package.)

## [0.17.0] - 2026-05-20

### Added

- **`extras` indexing on `scry__doc`** (scry-spec v1.1.0 FR4.B). New
  `extras TEXT` column on `scry__doc` stores the marker's `extras`
  field as compact JSON-text (NULL when absent). The fresh-install
  schema (`001_initial.sql`) includes the column directly; legacy
  databases get an idempotent `ALTER TABLE ADD COLUMN` on next
  migration run.
- **JSON1 query surface for `extras`** — the column is queryable via
  SQLite JSON1 (`json_extract`, `->>`, `json_each`) through
  `scry_sql`. Tool docstring updated with the new column and an
  example query.
- **Parser uptake** — `DocMarker.extras` propagates the
  `scry-parse>=1.1.0` `extras` attribute (single-depth scalar map);
  the ingestion path serializes to JSON-text on upsert. Older
  parsers degrade to an empty dict / NULL column.
- **Tests** — 7 new tests covering parser propagation, ingestion to
  the column, JSON1 round-trip, sparse-NULL semantics, and migration
  backfill on legacy DBs.

### Changed

- **`scry-parse` floor bumped to `>=1.1.0`** in `pyproject.toml`.

## [0.16.1] - 2026-05-19

### Changed

- **`scry_mint` `rationale` gloss aligned with scry-spec v1.0.7** —
  both the MCP tool-description docstring and the per-field
  instruction string returned by a `scry_mint` call now describe
  `rationale` as *why this artifact exists* (the problem it solves
  or role it fills), not as a consequence-of-not-reading or
  findability claim. The prior gloss ("consequence of NOT reading")
  silently misfired on `design`, `spec`, and track-wake markers and
  produced authoring errors in the field. New gloss carries positive
  framing + explicit findability exclusion + lesson-case
  clarification. No parser or DB schema change.

## [0.16.0] - 2026-05-17

### Fixed

- **Transient SQLite disk-I/O errors under concurrent write load** —
  bumped `busy_timeout` and added a small retry loop around
  disk-I/O failures inside the writer path. Surfaces on busy
  multi-track projects where many wakes index simultaneously.

## [0.15.9] - 2026-05-16

### Fixed

- **scry_sql tool description out of sync with live schema** — the `Key
  tables:` block in the `scry_sql` docstring was missing columns that
  exist in the actual DB, and had no column listing for `scry__warning`.
  Six divergences fixed:

  1. `scry__anchor`: added `content_hash`, `created_at`, `updated_at`
  2. `scry__bind`: added `content_hash`, `created_at`, `updated_at`
  3. `scry__file`: added `last_modified`
  4. `scry__warning`: added full column list (`id, kind, marker_kind,
     marker_id, file_path, message, detected_at`) — previously had only
     a prose note with no queryable column info
  5. `scry__doc_tag_fts`: added explicit column list `(tag, doc_id
     UNINDEXED)` — agents need to know `doc_id` is available for joins
  6. `scry__doc_seeded_question_fts`: added explicit column list
     `(question, doc_id UNINDEXED)`

  The description is the agent-facing schema contract. A stale
  description causes silent query failures without any DB error.

## [0.15.8] - 2026-05-15

### Fixed

- **scry__file bloat causing DB corruption** — on projects with many
  symlinked sub-projects, `scry__file` body storage grew unbounded (74 MB
  observed), making WAL checkpoints risky under concurrent write load and
  leading to SQLite corruption ("file is not a database").

  Three-part fix to the body-indexing exclusion policy:

  1. **`.json` extension excluded** — package manifests, API responses, and
     preview caches are machine-generated; indexing their bodies adds no FTS
     value and adds significant bulk (1.6 MB of JSON in the affected project).

  2. **Dependency lock files excluded by filename** — `pnpm-lock.yaml`,
     `package-lock.json`, `yarn.lock`, `bun.lockb`, `Cargo.lock`,
     `poetry.lock`, `Gemfile.lock`, `composer.lock`, `pdm.lock`, `uv.lock`.
     Lock files were the single largest body contributors (100-230 KB each,
     many per project).

  3. **`agent/runtime/wakes/` path segment excluded** — wake system-prompt
     files are ephemeral (regenerated every wake), unique per session, and
     not useful for FTS. Excluding the path segment prevents constant re-index
     churn on frequently-changing files.

  4. **`_FILE_MAX_BYTES` reduced from 1 MB to 128 KB** — sufficient for any
     real source file; prevents generated TypeScript declarations and other
     large machine-generated files from slipping through the filename/extension
     filters.

## [0.15.7] - 2026-05-15

### Fixed

- **MCP reconnect failure (-32000 CONNECTION_CLOSED)** — On projects where
  `agent/projects/` contained a symlink back to the project root itself (circular
  self-reference), `_setup_existing_symlink_observers()` would start a recursive
  watchdog Observer on the same tree. inotify followed the circular path and
  immediately exhausted `max_user_watches`, raising `OSError: inotify watch limit
  reached`. This unhandled exception propagated through `watcher.start()` and
  `run_server()`, crashing the process before `mcp.run()` was reached. The MCP
  client saw `CONNECTION_CLOSED` (-32000).

  Two-part fix:
  1. `_schedule_for_symlink` now detects when a symlink's resolved target is the
     project root or an ancestor of it, and silently skips it (already watched by
     the main Observer).
  2. `obs.start()` is wrapped in `try/except OSError` with a graceful degradation
     warning, so large-project symlinks that would exceed the inotify watch limit
     log a warning and continue rather than crashing the server.

- **Main observer crash hardening** — `Observer.start()` in `watcher.start()` is
  also now wrapped with the same `OSError` guard.

### Added

- **Regression test** (`test_circular_symlink_does_not_crash_watcher`) — verifies
  that a project with a circular `agent/projects/self → project_root` symlink
  starts cleanly without raising.

## [0.15.6] - 2026-05-15

### Fixed

- **MCP connection timeout on startup** — `ScryWatcher.start()` was running the
  cold scan synchronously before `mcp.run()` was called. On large projects with
  many symlinked sub-projects and `scry__file` body indexing, the scan takes 30+
  seconds, causing every MCP client to time out on the initialize handshake. Cold
  scan now runs in a background daemon thread so `mcp.run()` starts accepting
  connections immediately.

### Added

- **MCP handshake smoke test** (`tests/test_server_handshake.py`) — starts
  `python -m scry` in a subprocess, sends an MCP `initialize` request, and asserts
  a valid response arrives within 5 s. Catches the startup-blocking regression
  that shipped clean through prior test suites.

- **Improved `scry_mint` field guidance** — `scry_mint` and `scry_mint_with_check`
  now return authoring instructions aligned with FR4.A (wake.md Entry 008):
  summary `Also:` keyword cluster, tag classifier+bare-keyword forms, verb-shaped
  `applies` triggers, fragment-query `seeded_questions`.

### Internal

- 144/144 tests pass.

---

## [0.15.5] - 2026-05-15

### Changed

- **Minimum scry-parse raised to 1.0.8** — FR11.6 v1.0.4 conformance: single-line
  `@scry.bind` markers inside HTML (`<!-- ... -->`) or C-style (`/* ... */`) block
  comments now correctly strip the closing delimiter from the `comment` field.
  Users on scry-parse 1.0.7 would leak ` -->` or ` */` into comment values.
  Constraint updated from `>=1.0.7` to `>=1.0.8`.

### Internal

- 143/143 tests pass.

---

## [0.15.4] - 2026-05-15

### Added

- **`path` parameter on `scry_surface`** — optional scope for targeted re-indexing.
  - `path=None` (default) — full corpus walk, unchanged behavior.
  - `path=<file>` — re-index exactly one file; counts reflect that one file.
  - `path=<directory>` — re-index every file under that directory, recursively.
  - Scoped reconciliation: `flagged_missing`, `misplaced_doc` warnings, and
    `force=True` hard-deletes are all scoped to the path. Docs outside the scope
    are never flagged as missing by a scoped surface call.
  - Non-existent path returns a clear `{"error": "...", "scope": path}` response
    (via the MCP tool wrapper) or raises `ValueError` (service layer).
  - Result shape gains a `scope` field echoing the `path` argument (`null` for
    a full walk).

### Internal

- 143/143 tests pass (6 new: `test_surface_full_walk_unchanged`,
  `test_surface_single_file`, `test_surface_directory_recursive`,
  `test_surface_scoped_missing`, `test_surface_scoped_force`,
  `test_surface_nonexistent_path`).

---

## [0.15.3] - 2026-05-15

### Fixed

- **`__version__` corrected to match pyproject.toml** — `src/scry/__init__.py` was
  stuck at `"0.15.1"` after the v0.15.2 version bump (pyproject.toml was updated but
  `__init__.py` was not). `scry.__version__` now returns the correct value.

### Internal

- 137/137 tests pass.

---

## [0.15.2] - 2026-05-15

### Changed

- **Minimum scry-parse raised to 1.0.7** — FR11.4 strict array enforcement for
  `depends_on`, `implements`, and `supersedes` fields landed in scry-parse 1.0.7.
  Users on 1.0.6 would silently accept scalar values for these fields, producing
  non-conformant behavior. Constraint updated from `>=1.0.6` to `>=1.0.7`.

### Internal

- 137/137 tests pass.

---

## [0.15.1] - 2026-05-15

### Fixed

- **Legacy FTS trigger cleanup on startup** — `run_migrations()` now calls
  `_cleanup_legacy_triggers()` which drops six triggers (`scry__doc_tag_ai/ad`,
  `scry__doc_sq_ai/ad`, `scry__anchor_sq_ai/ad`) that were created by pre-0.12.0
  schema versions. These triggers used content-backed FTS5 delete syntax on standard
  FTS5 tables, causing `sqlite3.OperationalError: SQL logic error` when deleting rows
  from `scry__doc_tag` or `scry__doc_sq`. The cleanup is idempotent (`DROP TRIGGER IF
  EXISTS`) so it is safe to run on fresh databases.

### Internal

- 137/137 tests pass.

---

## [0.15.0] - 2026-05-15

### Fixed

- **`implements` and `supersedes` typed as `list[str]`** — `DocMarker` fields were
  `str | None`; now `list[str]` (matching scry-parse >=1.0.6 which changed these
  from scalar to array in its `_strict_array` validation). Added `_coerce_list_field`
  shim so scry-mcp handles both 1.0.5 (str) and 1.0.6 (list[str]) at runtime.
- **`_sync_relationships` array passthrough** — no longer wraps `marker.implements`
  / `marker.supersedes` in `[...]`; passes the list directly to `_sync_rel_predicate`
  so all elements (not just the stringified list) are inserted into `scry__rel`.
- **Test fixture updated** — `DOC_WITH_OPTIONALS` uses YAML array syntax for
  `implements` and `supersedes` (e.g. `implements:\n  - spec.foo~bbbbbbbb`) so it
  works correctly with both scry-parse 1.0.5 and 1.0.6.

### Changed

- **`scry-parse` requirement bumped to `>=1.0.6`** — picks up array relationship
  fields and FR11.4 strict-array enforcement for `implements`/`supersedes`.
- **`uv.lock` updated** — scry-parse 1.0.5 → 1.0.6.

### Added

- **Code-construct exclusion integration tests** — `test_fenced_code_block_markers_not_indexed`
  and `test_inline_code_markers_not_indexed` verify that markers inside fenced code blocks
  and inline code spans are not indexed by scry-mcp's surface/reindex pipeline (CR-1 proxy).

### Internal

- 137/137 tests pass.

---

## [0.14.0] - 2026-05-15

### Fixed

- **Anchor `id` column in mint** — `mint.py` was querying `name` as the PK column for
  anchors; corrected to `id` to match the schema in `001_initial.sql`.
- **`tags` and `seeded_questions` typed as `list[str]`** — `markers.py` types were
  `str | None`; now correctly `list[str]`. Fixes downstream crashes when iterating
  these fields.
- **`relationship.py` fully rewritten for `scry__rel`** — previous version referenced
  the removed `doc_relationship` table. Now reads/writes `scry__rel` with correct
  columns (`from_id`, `to_id`, `predicate`, `fragment`). Covers `depends_on`,
  `implements`, and `supersedes` predicates.
- **Test suite updated to new schema** — `test_markers.py`, `test_mint.py`,
  `test_relationship.py`, `test_surface.py` updated for `scry__rel` and the anchor
  `id`/`doc_id` column layout. 135/135 tests pass.

---

## [0.13.0] - 2026-05-15

### Added

- **`scry__file` body index** — all git-tracked text files are indexed into
  `scry__file` (path, doc_id, body, content_hash) with exclusions for binary
  extensions, paths matching `node_modules`/`dist`/`.venv`/etc., files >1 MB,
  lines >10k chars, and LICENSE files. FTS5 (porter + unicode61) makes the body
  searchable.
- **`scry_grep` MCP tool** — full-text search over `scry__file_fts`. Supports
  `kind`, `status`, and `path_glob` filters; returns one hit per file with a BM25-
  ranked snippet (matched terms highlighted with `<mark>` tags). 25 new tests.
- **Single-schema migration** — `001_initial.sql` is the only migration file.
  Migration files `002`–`006` deleted; `migration.py` simplified to run
  `001_initial.sql` once at startup with no migration-tracking table. DB is a
  pure cache: drop and re-index at any time.
- **`scry__file` added to `SINK_TABLES`** — `scry_sink` now truncates the file
  body index along with the marker tables.

### Changed

- **`scry-parse` upgraded to `>=1.0.5`** — picks up phantom-marker suppression
  for code blocks and Python single-line string literals (prevents false marker
  rows from code like `"marker_open": f"<!-- @scry.anchor {ident}"`).
- **`scry_sink` elicitation message updated** — `doc_relationship` → `scry__rel`,
  `scry__file` added to listed tables.
- **`scry_sql` docstring updated** — `scry__file` and `scry__file_fts` documented;
  migration table entry removed.

### Internal

- 135/135 tests pass (25 new for grep/file indexing).

---

## [0.12.0] - 2026-05-15

### Fixed

- **Local `scry-parse` source override removed** — `[tool.uv.sources]` override
  for a local path to `scry-parse` removed now that v1.0.5 is on PyPI.

### Internal

- 135/135 tests pass.

---

## [0.11.0] - 2026-05-15

### Added

- **`scry_sink` MCP tool** — operational mirror of `scry_surface`: lowers the
  index back to disk-only state. Truncates `scry__doc`, `scry__anchor`,
  `scry__bind`, `doc_relationship`, and `scry__warning` in a single atomic
  transaction. Schema is preserved; FTS tables update via existing AFTER DELETE
  triggers; the migration table is not touched. Disk markers are never modified.
  Tool description: `scry_sink: lower the index back to disk-only state. The DB
  forgets; the disk remembers.`
- **MCP elicitation on `scry_sink`** — the tool requires protocol-level user
  confirmation before executing. It computes live row counts and displays them
  in the elicitation prompt before proceeding. If the user declines, cancels, or
  elicitation is unavailable, the operation fails closed (no data deleted). This
  establishes the elicitation pattern for future destructive scry tools.
- **`then_surface` parameter on `scry_sink`** — `then_surface: bool = False`; if
  true, runs `scry_surface()` immediately after the sink in a single call,
  expressing "reset + reindex."
- 5 new tests: `test_sink_truncates_all_tables`, `test_sink_preserves_schema`,
  `test_sink_atomic`, `test_sink_then_surface`, `test_sink_requires_elicitation`.

---

## [0.10.4] - 2026-05-14

### Fixed

- **`__version__` string corrected to match `pyproject.toml`** — releases 0.10.1 through 0.10.3
  were published with `__version__ = "0.10.0"` in `src/scry/__init__.py` because the string
  was not updated when `pyproject.toml` was bumped. `scry --version` and any programmatic
  read of `scry.__version__` reported the wrong value. Now `__version__ = "0.10.4"` and
  matches the installed package version.

---

## [0.10.3] - 2026-05-14

### Fixed

- **Tightened `scry-parse` minimum constraint from `>=1.0.0` to `>=1.0.1`** — block-comment
  support (JSDoc `/** */`, C `/* */`, OCaml `(* *)`, Haskell `{- -}`, PowerShell `<# #>`) was
  added in scry-parse v1.0.1. Declaring `>=1.0.0` allowed users with a cached 1.0.0 to install
  it alongside scry-mcp 0.10.2, breaking marker parsing in any language using block-comment
  comment syntax. The 0.10.2 release depended on this feature but did not constrain for it.

---

## [0.10.2] - 2026-05-14

### Added

- **`scry_mint_with_check` MCP tool** — preferred minter; wraps `scry_mint` with clearer
  docstring framing and is the explicit preferred entry point for agents. Exposes the same
  tier-1/tier-2 collision warnings already present in `scry_mint` but under a name that
  signals its recommended status. Register via `mcp.tool()(scry_mint_with_check)`.

### Changed

- **Upgraded `scry-parse` dependency from 1.0.0 to 1.0.2** — picks up block-comment
  support (JSDoc `/** */`, C `/* */`, OCaml `(* *)`, Haskell `{- -}`, PowerShell `<# #>`)
  added in v1.0.1. Without this, scry markers inside block-comment style in `.js`/`.ts`/
  `.c`/`.hs` files silently failed to parse. Also includes `check_cycles()` added in v1.0.2.

## [0.10.1] - 2026-05-14

### Fixed

- **Stale `depends_on_cycle` warnings now cleared on re-index** — when a
  marker previously recorded a cycle warning and the cycle is subsequently
  fixed, the old warning was not removed on re-index. `upsert_doc` now
  deletes existing `depends_on_cycle` warnings for the marker before
  re-evaluating relationships, so the warning table stays accurate after
  edits.

### Internal

- 1 new regression test (`test_cycle_warning_cleared_when_cycle_fixed`).
- 98/98 tests pass.

---

## [0.10.0] - 2026-05-14

### Added

- **`implements` and `supersedes` fields now indexed** — `@scry.entry` markers
  with `implements` or `supersedes` fields are persisted to `scry__doc` and
  queryable via `scry_sql`. Previously these optional spec fields (FR4) were
  parsed but silently dropped.

- **`depends_on` relationships auto-populated into `doc_relationship`** —
  `@scry.entry` markers with a `depends_on` list now drive `doc_relationship`
  inserts automatically on surface/watch. Cycle detection (FR12) runs at index
  time; cycles are recorded as `depends_on_cycle` warnings in `scry__warning`
  rather than halting the index. The `doc_relationship` table is now the
  authoritative source for dependency edges and is kept in sync on every
  file change.

- **`scry_sql` docstring** — the `scry__doc` column list now enumerates
  `implements`, `supersedes`, and `doc_relationship` notes so agents know
  these fields are queryable.

### Changed

- **`_sync_relationships`** (new internal helper in `surface.py`) — clears all
  `depends_on` rows for a doc before re-inserting from the current marker body,
  ensuring stale edges are removed when a marker is edited.

### Internal

- 97/97 tests pass (6 new tests covering implements/supersedes persistence,
  depends_on edge insertion, cycle detection at index time, and
  depends_on_cycle warning generation).

---

## [0.9.0] - 2026-05-14

### Added

- **`scry_mint` now returns collision warnings** — `mint()` service function
  and `scry_mint` MCP tool return `tier1_collisions` and `tier2_neighbors`
  alongside the freshly-minted ID when matching markers exist in the DB.

  - **Tier 1** (`tier1_collisions`): markers with the same prefix already in
    scry. If a tier-1 hit is the same logical concept, abandon the new ID and
    reference the existing one — stranded IDs pollute scry.
  - **Tier 2** (`tier2_neighbors`): markers in the same kind + first-segment
    family (informational; may reveal related prior work).
  - `bind` minting is exempt — bind IDs are file-scoped, no global collision
    semantics apply.

  This makes `scry_mint` equivalent to the previously-separate
  `scry_mint_with_check` wrapper, unifying the two call sites.

### Internal

- `_check_collisions(conn, kind, prefix)` added to `scry/service/mint.py`.
- `_SUMMARY_COL` mapping added to support per-table summary column lookup.
- 10 new tests covering tier-1 exact-prefix collisions, tier-2 family
  neighbors, tier-1/tier-2 disjointness, bind exemption, and anchor kind.
- 91/91 tests pass.

---

## [0.8.0] - 2026-05-14

### Changed

- **Parser delegated to `scry-parse`** — the inline parsing engine in
  `src/scry/domain/markers.py` is replaced by a thin adapter over the
  `scry-parse>=1.0.0` library. This makes `scry-parse` the single source of
  truth for scry-spec v1.0 parsing semantics; spec updates now flow through
  one library rather than two parallel implementations.

- **`requires-python` bumped to `>=3.11`** — required by `scry-parse`.

- **`STATUS_VALUES` now sourced from `scry_parse.BASELINE_STATUSES`** —
  guarantees consistency between scry-mcp's mint hints and the spec library.

- **Mixed inline+block bind behavior** (FR2 mutual exclusion): the inline
  parser silently skipped these markers; scry-parse accepts-and-discards
  (uses the inline comment, ignores the block body). Both behaviors are
  spec-conformant — the spec's MUST NOT is against producing *two* records,
  not against producing one.

### Added

- `scry-parse>=1.0.0` runtime dependency.

### Removed

- Inline parsing engine (~250 lines of custom regex/YAML parse loop). Parsing
  logic now lives in `scry-parse`. The `strip_markers_from_content` function
  (used by `scry_scrub`) remains local — `scry-parse` has no strip API.

### Internal

- 83/83 tests pass against the new adapter.

---

## [0.7.0] - 2026-05-14

### BREAKING CHANGES

**Replaced `@scry.impl` / `@scry.test` with `@scry.bind` (scry-spec v1.0 FR2).**

The parser no longer recognizes `@scry.impl` or `@scry.test` line markers.
Scry now recognizes exactly three marker kinds:

- `@scry.entry` (block) — unified knowledge-graph entry
- `@scry.anchor` (block) — named code location bookmark
- `@scry.bind` (line or block) — universal binding marker (replaces impl + test)

**Database tables `scry__impl` and `scry__test` are dropped** (migration 004).
Data from these tables is not migrated — these were index tables rebuilt from
source scans. Re-run `scry surface` after upgrading to repopulate `scry__bind`.

**`scry__doc` kind and status columns no longer have CHECK constraints.**
Unknown kind and status values are preserved as-is (FR8/FR9).

If you have files with `@scry.impl` or `@scry.test`, migrate them:

```bash
# @scry.impl validate-jwt~a1b2c3d4 spec.auth~xyz#FR3
# becomes:
# @scry.bind validate-jwt~a1b2c3d4 spec.auth~xyz#FR3

find . -name "*.py" -o -name "*.ts" | xargs sed -i \
  -e 's/@scry\.impl/@scry.bind/g' \
  -e 's/@scry\.test/@scry.bind/g'
```

### Added

- **`@scry.bind` marker** — universal binding marker per scry-spec v1.0 FR2.
  Replaces the separate `@scry.impl` and `@scry.test` markers with a single
  generic binding that relates any source to any target artifact or anchor.
- **Block form for `@scry.bind`** — multi-line commentary via
  `@scry.bind {local-id} {ref}` + free-form text + `@scry.bind.end`.
- **Comma-expanded loose anchors** — a single `@scry.bind` with
  `spec.auth~xyz#FR1,FR2,FR3` expands to three binding records.
- **Optional `comment` field** — free-form text after the ref on single-line
  form is indexed and queryable.
- **`scry__bind` table** — stores binding records with `local_id`, `ref`,
  `comment`, `file_path`, `content_hash` fields.
- **Migration 004** — creates `scry__bind`, drops `scry__impl`/`scry__test`,
  and relaxes `scry__doc` kind/status constraints.
- **Kind preservation (FR8)** — unknown kind values are stored as-is;
  no silent coercion to `internal`.
- **Status preservation (FR9)** — custom status values preserved as-is.
- **v1.0 baseline statuses** — `STATUS_VALUES = ("draft", "active", "deprecated")`.

### Removed

- `@scry.impl` line marker — replaced by `@scry.bind`.
- `@scry.test` line marker — replaced by `@scry.bind`.
- `ImplMarker` / `TestMarker` dataclasses — replaced by `BindMarker`.
- `ParseResult.impls` / `ParseResult.tests` fields — replaced by `ParseResult.binds`.
- `upsert_impl()` / `upsert_test()` surface helpers — replaced by `upsert_bind()`.
- `scry__impl` and `scry__test` tables.
- Kind coercion: unknown kinds no longer silently map to `internal`.
- Old status values `approved`, `stale`, `complete` from `STATUS_VALUES`
  (these continue to work as custom values and are preserved as-is).

## [0.6.0] - 2026-05-14

### BREAKING CHANGES

**Removed legacy `@scry.doc` and `@scry.file` markers (scry-spec v1.0).**

The parser no longer recognizes `@scry.doc` or `@scry.file` block markers.
Scry now recognizes exactly four marker kinds:

- `@scry.entry` (block) — unified knowledge-graph entry
- `@scry.anchor` (block) — named code location bookmark
- `@scry.impl` (line) — implementation linkage
- `@scry.test` (line) — test linkage

If you have files with legacy markers, migrate them:

```bash
find . \( -name "*.md" -o -name "*.py" \) | xargs sed -i \
  -e 's/@scry\.doc\.end/@scry.entry.end/g' \
  -e 's/@scry\.doc/@scry.entry/g' \
  -e 's/@scry\.file\.end/@scry.entry.end/g' \
  -e 's/@scry\.file/@scry.entry/g'
```

### Added

- **scry-spec v1.0 conformance** — four marker types only; no legacy aliases.
- **Extended baseline kinds** — `DOC_KIND_VALUES` now includes `lesson`,
  `report`, `audit`, `research`, and `code` in addition to the original seven.
  Unknown kinds map to `internal` instead of being rejected.
- **Database migration 003** — drops `scry__file` table (and its FTS/triggers),
  recreates `scry__doc` with the expanded kind `CHECK` constraint.

### Removed

- `@scry.doc` marker support (parser, mint, tests, README examples)
- `@scry.file` marker support (parser, mint, tests, README examples)
- `FileMarker` dataclass
- `ParseResult.files` field
- `upsert_file` function
- `scry__file` table, `scry__file_fts` FTS table, and related triggers

## [0.5.4] - 2026-05-14

### Added

- **`@scry.entry` block marker** — unified replacement for `@scry.doc` (markdown) and
  `@scry.file` (code). Both legacy kinds remain supported for backward compatibility.
  `@scry.entry` indexes into `scry__doc`, eliminating agent confusion about which marker
  type to use. See design doc at `~/.acp/agent/design/scry-entry-marker-migration.md`.
- **`entry` mint kind** — `scry_mint kind=entry prefix=design.X` now works and returns
  the `@scry.entry` template. Prefix rules match `doc` (must contain a dot).

## [0.5.3] - 2026-05-14

### Fixed

- `__version__` in `__init__.py` now correctly reports `0.5.3` (was accidentally left at
  `0.5.1` in 0.5.2 — all watcher fixes were present; only the version string was wrong).
- `sys` import moved to module level in `watcher.py` for cleaner style.
- **Startup sanity check**: `cold_scan` now logs the surface result to `stderr` when
  net-new markers are indexed or markers are flagged missing. When >5 net-new docs are
  discovered, it emits an explicit `WARNING` line noting that watcher drift likely occurred.
  Makes behind-watcher situations visible in server logs without manual inspection.

## [0.5.2] - 2026-05-14

### Fixed

- **Watcher drift bug**: `_Handler._excluded` was calling `Path(path).parts` on the
  absolute filesystem path, not the path relative to the project root. For projects
  installed under a dotted ancestor directory (e.g. `~/.acp/projects/...`), the `.acp`
  component matched the `startswith(".")` guard and caused every `on_created` /
  `on_modified` event to be silently dropped. The watcher appeared to run but indexed
  nothing after the initial cold scan. Fix: compute `Path(path).relative_to(project_root)`
  before checking parts. Files outside the project root are now excluded (safe) rather
  than accidentally excluded via the dotted-ancestor path.
- **Watcher error visibility**: `_Debouncer._fire` now logs exceptions to `stderr` instead
  of silently swallowing them. The watcher still never crashes on per-event errors; it just
  makes them visible.

### Tests

- Added `test_excluded_uses_relative_path` regression test covering the dotted-ancestor
  path bug — verifies that files inside the project are not excluded, dotted dirs inside
  the project are still excluded, and files outside the project root are excluded.

## [0.5.1] - 2026-05-14

### Added

- `scry scrub` CLI subcommand exposing the scrub operation directly from the
  shell. Accepts `--include-agent` to opt in to full scrubbing (prior behavior).
- `scry_scrub` MCP tool now accepts `include_agent: bool = false` parameter.
  Update the tool description to document the new default-exclusion behavior.

### Changed

- **Default scrub scope narrowed**: `scry scrub` and `scry_scrub` now skip
  `agent/**` and any `AGENT.md` file by default. Only tracked files outside
  the agent workspace are scrubbed. This matches the common workflow where
  `agent/` is excluded from git via `.git/info/exclude` — those files don't
  need clean markers for PR submission, and scrubbing them was noise.
- Pass `--include-agent` (CLI) or `include_agent=true` (MCP) to restore the
  prior behavior: scrub everything and remove the `agent/` directory.
- Result dict now includes `skipped_agent` (list of paths not scrubbed) and
  `skipped_agent_hint` when agent files were excluded.

## [0.3.0] - 2026-05-06

### Added

- `scry__warning` table for lint-style misplacement warnings, queryable
  via `scry_sql`. Schema: `(id, kind, marker_kind, marker_id, file_path,
  message, detected_at)`.
- Location rule: `@scry.doc` markers belong inside `agent/`; `@scry.file`
  markers describe non-agent source. Misplaced markers are still indexed
  so agents can find them, but a row is recorded in `scry__warning`.
- `scry_surface` return now includes `warnings.counts`, `warnings.sample`,
  and a hint pointing to the table.
- Verbatim tool descriptions and FastMCP `instructions=` text — agents
  now see field-quality examples for `summary`/`rationale`/`applies` and
  the full table list at connect time.
- New migration `002_warnings.sql`.
- 7 new tests covering warning insert, no-warning happy paths, auto-clear
  on move/delete, and a regression test for `@scry.file` indexing.

### Notes

- Warnings are pure derived state. `scry_surface` wipes the table at
  the start of each call and rebuilds from the live walk; the watcher's
  `reindex_file` clears warnings for the touched path on each event.

## [0.2.1] - 2026-05-05

### Fixed

- Lowered `requires-python` from `>=3.11` to `>=3.10`. The code already
  uses `from __future__ import annotations` and no 3.11-only features,
  so the higher floor was unnecessarily blocking installs. The `mcp`
  dependency itself caps the floor at 3.10.

## [0.2.0] - 2026-05-05

### Added

- `scry` CLI dispatcher with subcommands: bare `scry` runs the MCP server
  (default), `scry init` scaffolds an `agent/` tree + driver dirs in the
  current project, `scry surface [--force]` runs a one-shot batch reindex,
  `scry version` prints the package version.
- `scry init` is ACP-aware: when `agent/commands/` or `agent/progress.yaml`
  exists, it preserves the tree and only adds scry-specific subdirs.
  Idempotent — safe to re-run.
- Local `.gitignore` written inside `agent/drivers/@<ns>/scry/` (ignoring
  `data/` and `runtime/`) instead of polluting the project's root
  `.gitignore`.
- `README.md`, `LICENSE` (MIT), and full publish metadata in
  `pyproject.toml` (authors, classifiers, URLs, keywords).

### Changed

- PyPI distribution name is `scry-mcp` (the bare `scry` name was already
  taken on PyPI by an unrelated SPARQL package). The import name and the
  installed console command remain `scry`.
- `__main__.py` now delegates to `scry.cli:main`. The MCP server boot
  logic moved to `scry.server.run_server`.
- Console script entry registered under the `scry` command via
  `[project.scripts]`.

## [0.1.0] - 2026-05-05

Initial implementation built from the spec
(`agent/specs/local.scry-marker-cache~draft.md`, FR1–FR28) and the design
doc (`agent/design/local.scry-architecture~draft.md`, DR1–DR18).

### Added

- Marker parser for `@scry.{doc,file,anchor,impl,test}` with positional
  exclusion and context-inferred comment-prefix stripping.
- SQLite cache schema with FTS5 indexes maintained by triggers; sequential
  migration runner driven by `src/scry/migrations/*.sql`.
- File watcher daemon: 150 ms debounce, lock-file primary election, cold
  scan, soft-delete for docs/files and hard-delete for anchors/impls/tests
  on file removal, binary-file skip, excluded-dir skip.
- Batch reindex (`scry_surface`) with `missing_since` flagging and
  `force=true` hard-delete sweep.
- `scry_sql` read-only gateway that rejects mutator keywords after stripping
  comments.
- `scry_mint` collision-free ID minter with prefix rules and marker schema
  responses for the five marker kinds.
- `scry_scrub` to produce a `<branch>--clean` git branch with markers
  stripped and the `agent/` directory removed.
- `scry_script` discovery + execution from bundled
  (`src/scry/scripts/`) and driver
  (`agent/drivers/@<namespace>/scry/scripts/`) directories. Bundled
  `validate_coverage` example included.
- `doc_relationship` insert helper with cycle detection (FR28). Not
  exposed as a tool — callable from validation scripts.
- 43 pytest unit tests covering markers, query, mint, surface, watcher,
  script, and relationship layers.

### Notes

- Two intentional deviations from the design doc:
  - Parser strips line markers from inside block bodies before YAML parse,
    so a stray `@scry.impl` text inside a doc body still allows the doc to
    be indexed (per FR7's expectation that the doc is preserved).
  - Added `service/relationship.py` for FR28 cycle-checked inserts because
    no MCP tool in the design exposes relationship writes; intended to be
    invoked from `scry_script` validators.

[0.1.0]: about:blank
