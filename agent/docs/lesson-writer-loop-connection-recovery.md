<!-- @scry.entry
id: lesson.scry-writer-loop-connection-recovery~42d0bf93
kind: lesson
status: active
weight: 0.9
tags:
  - "topic:scry-daemon"
  - "scry-daemon"
  - "topic:sqlite"
  - "sqlite"
  - "topic:writer-loop"
  - "writer-loop"
  - "topic:database-locked"
  - "database-locked"
  - "scope:scry-mcp"
  - "v0.41.0"
summary: >
  After "database is locked" OperationalError in _writer_loop, the
  sqlite3 connection is left with an open uncommitted implicit
  transaction. Without conn.rollback(), subsequent writes DML-succeed
  but never commit — the index silently stops updating. Fix: call
  conn.rollback() in the except block; if rollback fails, close and
  reopen the connection. Also: database is locked, conn.rollback,
  implicit transaction, writer loop stuck, sqlite3 bad state,
  OperationalError, connection recovery, scry index frozen after error,
  writes not committing, _writer_loop, v0.41.0.
rationale: >
  Prevents re-introducing this bug when modifying _writer_loop error
  handling. The symptom (index frozen, no crash, heartbeat alive) looks
  identical to other failure modes and was hard to distinguish without
  the error log.
applies: >
  modifying _writer_loop exception handling, adding retry logic for
  locked errors, investigating a frozen scry index after database errors
seeded_questions:
  - "Why does scry stop indexing after database is locked error?"
  - "writer loop not committing after OperationalError"
  - "sqlite3 implicit transaction bad state after exception"
  - "conn.rollback after database is locked"
  - "scry index frozen no crash heartbeat alive"
@scry.entry.end -->

# Lesson: writer loop needs conn.rollback() after OperationalError

## What happened

Daemon 99027 (v0.40.0) logged exactly 3 "database is locked" errors
around 05:57Z, then went silent. No crash. `watcher_heartbeat` and
`index_heartbeat` files continued updating normally. But nothing new
was committed to the DB after 05:52:36Z, 40+ minutes before we
restarted.

## Root cause

Python's `sqlite3` module uses an **implicit transaction model**: before
the first DML statement, Python silently issues `BEGIN`. When
`reindex_file()` raises `OperationalError: database is locked`, the
implicit transaction is open but the write lock was never acquired.

The `except` block caught and logged the error but did NOT call
`conn.rollback()`. The connection remained in this state:

- Implicit transaction open (waiting to commit)
- No writes in the transaction (the lock was denied before any writes)
- Subsequent DML calls append to the orphaned transaction
- When `conn.commit()` eventually runs, it encounters the error state
  and no-ops silently

## Symptom signature

- Exactly N "database is locked" errors logged
- No further errors after that
- `latest_update` frozen at a timestamp shortly before the errors
- `watcher_heartbeat` and `index_heartbeat` still fresh
- New files written to watched directories NOT indexed after 30s+

## Fix

```python
except Exception as exc:
    try:
        conn.rollback()
    except Exception:
        # Rollback failed — connection is unrecoverable; reopen it.
        try:
            conn.close()
        except Exception:
            pass
        conn = get_db(self.db_path)
    print(f"[scry watcher] error processing {kind}:{path_str!r}: {exc}", ...)
```

Applied in v0.41.0 (commit 96d7128).

## Why "database is locked" occurs

`DaemonServer._write_conn` and `ScryWatcher._writer_loop`'s `conn` are
TWO separate write connections in the same process. Under heavy MCP
write traffic (scry_mint, scry_scrub, surface), both compete for the
SQLite write lock. `surface()` on 33K files can hold the lock for
5–15 min, causing the 30s `busy_timeout` to expire.

Long-term fix: route all writes through the watcher's `_write_queue`
and eliminate `DaemonServer._write_conn`.
