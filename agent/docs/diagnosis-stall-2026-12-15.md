<!-- @scry.entry
id: research.scry-stall-diagnosis-2026-12-15~16bd3a85
kind: research
status: active
weight: 0.9
tags:
  - "topic:stall-diagnosis"
  - "stall-diagnosis"
  - "topic:scry-daemon"
  - "scry-daemon"
  - "topic:sqlite-lock"
  - "sqlite-lock"
  - "topic:watcher"
  - "watcher"
  - "scope:scry-mcp"
  - "v0.41.0"
summary: >
  Diagnosis of the 30-minute index stall observed on 2026-12-15. Two
  root causes found and fixed in v0.41.0: (1) "database is locked"
  OperationalError in _writer_loop left the sqlite3 connection in a bad
  implicit-transaction state — subsequent writes DML-succeeded but never
  committed; (2) _write_index_heartbeat() called unconditionally after
  every reindex_file, even for no-marker files, creating an inotify
  feedback loop that saturated the write queue with no-ops. Also:
  scry stall, 30 minute stall, canary probe fail, index frozen,
  database is locked, writer loop stuck, heartbeat feedback loop,
  implicit transaction, conn.rollback, v0.41.0.
rationale: >
  Preserves the evidence chain so future wakes can distinguish these
  two root causes from the inotify-overflow stall (v0.35.0, different
  mechanism). Without this doc, the same failure modes will be diagnosed
  from scratch.
applies: >
  investigating a frozen scry index, diagnosing canary probe failures,
  reviewing scry-mcp write-path changes, understanding v0.41.0 changes
seeded_questions:
  - "Why does the scry index freeze after database is locked errors?"
  - "scry writer loop stuck after OperationalError"
  - "What causes the index_heartbeat feedback loop?"
  - "Why does _write_index_heartbeat cause an infinite loop?"
  - "scry canary probe fail index frozen 30 minutes"
  - "database is locked connection bad state sqlite3 implicit transaction"
@scry.entry.end -->

# Scry 30-minute stall — diagnosis 2026-12-15

**Date:** 2026-12-15T05:20Z – 06:10Z
**Observed by:** scry-worker n=1 (instance wake)
**Fixed in:** v0.41.0 (commit 96d7128)
**Directive:** stop shipping builds, diagnose the stall with evidence

---

## Symptoms

Canary probe 1 (5 min after daemon start) returned `canary_index_s:
null`. DB `latest_update` was stuck. The daemon (PID 99027) reported
alive via `watcher_heartbeat` and `index_heartbeat` files, but nothing
new was indexed.

```
[scry watcher] error processing modify:'...events/2026-12-15.jsonl': database is locked
[scry watcher] error processing modify:'...index_heartbeat': database is locked
[scry watcher] error processing modify:'...transcript.jsonl': database is locked
```

After these 3 errors, no further log output but no crash. Index stuck
at `2026-12-15 05:52:36` while agent sessions continued writing files.
Test files written to `scry-health-monitor/` were NOT indexed 15–30s
later.

---

## Root Cause 1 — connection bad state after "database is locked"

**Code location:** `_writer_loop()` in `src/scry/service/watcher.py`

**Mechanism:**

Python's `sqlite3` module uses an *implicit transaction model*: before
the first DML statement on a connection, Python silently issues `BEGIN`.
When `reindex_file()` raises `OperationalError: database is locked`,
the connection has already begun the implicit transaction but has not
committed it. The `except` block caught the error and logged it — but
did **not** call `conn.rollback()`.

After the exception, the connection remains in this state: an open
uncommitted transaction with the write lock NOT held (the lock was
denied). Every subsequent DML call on the same connection appends to
the orphaned transaction. `conn.commit()` (called at the end of
`reindex_file`) eventually runs but against a transaction that is now
in an error state, so it no-ops or throws silently.

Net effect: writer loop appears active (no crash, `_write_queue`
drains, `index_heartbeat` file updates) but nothing commits to the DB.

**Evidence:**

- Exactly 3 "database is locked" errors logged at ~05:57Z
- No further errors after that point
- `latest_update` frozen at 05:52:36 (5 min before errors)
- Write lock acquired in 0.00s in test (no competing writer)
- Test file at `scry-health-monitor/` NOT indexed after 30s

**Fix (v0.41.0):**

```python
except Exception as exc:
    try:
        conn.rollback()
    except Exception:
        # Rollback failed — connection unrecoverable; reopen it.
        try:
            conn.close()
        except Exception:
            pass
        conn = get_db(self.db_path)
    print(f"[scry watcher] error processing {kind}:{path_str!r}: {exc}", ...)
```

---

## Root Cause 2 — index_heartbeat feedback loop

**Code location:** `_writer_loop()`, modify branch

**Mechanism:**

The writer loop's modify branch called `_write_index_heartbeat()`
unconditionally after every `reindex_file()`, regardless of whether the
file had any `@scry.entry` markers:

```python
# BEFORE fix (v0.40.0):
reindex_file(conn, path, self.project_root)
self._write_index_heartbeat()   # ← always called
```

`_write_index_heartbeat()` writes a timestamp to the
`index_heartbeat` file. That write triggers a new inotify MODIFY event.
The debouncer fires 150ms later, enqueuing `index_heartbeat` as a
modify event. The writer picks it up, calls `reindex_file(index_heartbeat)`
(no markers → no DB change), then calls `_write_index_heartbeat()` again.
Loop repeats at ~300ms/cycle (150ms debounce + processing).

Under sustained agent load, this loop ran continuously, filling the
write queue with `index_heartbeat` no-ops and crowding out real file
events (canary, new source files).

**Evidence:**

- `index_heartbeat` file updated continuously (38s after test write)
- `watcher_heartbeat` stable 30s intervals (HeartbeatThread independent)
- Write queue never idle between real events

**Fix (v0.41.0):**

```python
result = reindex_file(conn, path, self.project_root)
# Only update the heartbeat when markers were actually found.
if result.docs:
    self._write_index_heartbeat()
```

---

## Contributing factors (not fixed here)

**Two write connections in the daemon process:**

`DaemonServer.start()` opens `self._write_conn` after the cold scan.
`ScryWatcher._writer_loop` opens its own connection. Under heavy MCP
write traffic (scry_mint, scry_scrub), both connections compete for the
SQLite write lock. `busy_timeout = 30000` handles most contention, but
`surface()` can hold the write lock for 5–15 min on 33K files,
causing the 30s timeout to expire and generating "database is locked"
errors.

Recommendation: eliminate `DaemonServer._write_conn` and route all
writes through the watcher's `_write_queue`. (Deferred — not v0.41.0.)

**inotify kernel queue:**

`fs.inotify.max_queued_events = 16384` fills in ~3s under 150+ agent
tracks. Overflow recovery (v0.35.0) handles this, but high overflow
rate (~20/min) means rescans are almost continuous. Raising the kernel
limit to 262144 would significantly reduce overflow frequency.
(Requires sudo — originator action.)

---

## v0.41.0 summary

| Bug | Mechanism | Fix |
|-----|-----------|-----|
| Connection bad state | No `conn.rollback()` after OperationalError | Add rollback + reopen on failure |
| Heartbeat feedback loop | `_write_index_heartbeat()` unconditional | Only call when `result.docs` non-empty |
| Version mismatch | pyproject.toml still "0.39.0" | Bumped to "0.41.0" |

Installed as editable (`uv tool install --editable /mnt/ext/scry`) and
daemon restarted at 2026-12-15T06:10:47Z (PID 249117).
