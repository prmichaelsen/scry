<!-- @scry.entry
id: lesson.scry-daemon-early-write-conn-eliminates-wal-split-brain~637a7a73
kind: lesson
status: active
weight: 0.95
tags:
  - "topic:sqlite"
  - "sqlite"
  - "topic:wal"
  - "wal"
  - "topic:daemon"
  - "daemon"
  - "topic:split-brain"
  - "split-brain"
  - "scry-daemon"
  - "disk-io-error"
  - "shm"
  - "write-conn"
summary: >
  Opening _write_conn EARLY in DaemonServer.start() (before migrations
  and the catch-up scan) eliminates the WAL/SHM split-brain window that
  caused the 2026-12-15T14Z "disk I/O error" outage. Root cause: v0.44.0
  opened _write_conn only AFTER the catch-up scan. Any external read-write
  process opening the DB during that startup window got its own SHM without
  the daemon's registered writer, checkpoint-truncated the WAL, and left
  SHM.mxFrame=225 while WAL=0 bytes. All subsequent readers got "disk I/O
  error". Fix: open _write_conn at the top of start(), before run_migrations()
  and before _catch_up_scan(). Pass the already-open conn to run_migrations()
  so no second connection is created. Have _catch_up_scan() use _write_conn
  directly, not get_db(). Also: WAL truncated during startup, SHM mxFrame
  stale, running daemon outage, split-brain window, early write connection,
  _write_conn before scan, WAL-index corruption, v0.46.0.
rationale: >
  Prevents re-introducing the startup split-brain window that caused the
  2026-12-15T14Z all-reader outage. Any refactor that moves the _write_conn
  open call later in start() (after migrations or after the catch-up scan)
  recreates the window.
applies: >
  modifying DaemonServer.start() initialization order, adding connections
  during daemon startup, refactoring catch-up scan or migration logic,
  debugging disk I/O error after daemon is already running
seeded_questions:
  - "Why does scry return disk I/O error while daemon is running?"
  - "WAL truncated while daemon running disk I/O error"
  - "split-brain SHM mxFrame 225 WAL empty"
  - "early _write_conn eliminates split-brain"
  - "daemon startup window WAL truncation"
  - "scry-mcp 0.44.0 running outage cause"
@scry.entry.end -->

# Lesson: open _write_conn early to eliminate WAL split-brain

**Applies to:** DaemonServer.start() in scry-mcp v0.46.0+

## Root cause

v0.44.0 opened `_write_conn` only *after* `run_migrations()` and
`_catch_up_scan()`.  Those two steps each opened their own read-write
connections and closed them when done.

The window between the last `conn.close()` and the
`self._write_conn = get_db(...)` call was the split-brain trigger:

1. External read-write process (e.g. another `scry surface` call)
   opens the DB during the window.
2. At close, SQLite runs `wal_checkpoint(PASSIVE)` automatically — no
   registered writers remain, so it succeeds and truncates the WAL.
3. The SHM still carries the old `mxFrame` from before the truncation
   (mmap is not flushed immediately).
4. Daemon opens `_write_conn`; its SHM mapping sees `mxFrame=225` but
   the WAL file is 0 bytes.
5. Any reader that tries to replay the missing WAL frames gets
   `SQLITE_IOERR` ("disk I/O error").

## Fix (v0.46.0)

Open `_write_conn` **at the top of `start()`**, before migrations
and before the catch-up scan:

```python
def start(self) -> None:
    self._acquire_lock()
    # Conditional SHM deletion (only when WAL absent/empty)
    ...
    # EARLY: open write conn so daemon always has a registered writer
    self._write_conn = get_db(self._db_path)
    # Migrations on the same connection — no second conn
    run_migrations(conn=self._write_conn)
    self._bind_socket()
    ...
    # Catch-up scan uses _write_conn directly
    self._catch_up_scan()
    # No second get_db() call here
```

`_catch_up_scan()` uses `self._write_conn` directly and does NOT
call `conn.close()` at the end. It calls `self._write_conn.rollback()`
in the except clause to leave the conn clean on failure.

## Self-heal (v0.46.0 addition)

If the split-brain somehow occurs anyway (e.g. while the daemon is
already running), `_dispatch()` catches
`sqlite3.OperationalError("disk I/O error")` and calls
`_reconnect_write_conn()`: close the broken conn, delete SHM,
reopen via `get_db()`. Subsequent calls succeed without a manual
restart.

## Invariant to preserve

**_write_conn must be open from the moment the DB file exists on
disk until stop() closes it.** Any refactor that creates a window
where the DB file exists but _write_conn is None recreates the
split-brain risk.
