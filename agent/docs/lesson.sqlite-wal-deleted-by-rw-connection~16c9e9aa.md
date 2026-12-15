<!-- @scry.entry
id: lesson.sqlite-wal-deleted-by-rw-connection~16c9e9aa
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
  - "topic:scry-db-health"
  - "scry-db-health"
  - "sqlite-wal-deleted"
  - "read-only-connection"
  - "proc-fd-deleted"
summary: >
  When a process other than the SQLite daemon opens a read-write connection
  to a WAL-mode database and then closes it as the last read-write connection
  in that OS process, SQLite unlinks the -wal and -shm files from the
  filesystem. The daemon's fd still points to the WAL inode, so the daemon
  can still write, but every new connection sees an empty -wal (fresh inode)
  and therefore reads a stale database state. The fix is to open all
  non-daemon connections with the sqlite3 "mode=ro" URI parameter
  (`sqlite3.connect("file:path?mode=ro", uri=True)`). Read-only connections
  never trigger WAL cleanup on close. Detection: check
  `/proc/<daemon-pid>/fd` for entries containing "project.db-wal (deleted)".
  Also: WAL unlinked by external process, sqlite3 wal deleted fd, mode=ro
  URI, get_db_readonly, WAL inode detached, project.db-wal (deleted),
  scry-health-monitor probe, last read-write connection unlinks WAL.
rationale: >
  Caused a 7-hour scry outage (2026-12-15, v0.44.0). The health-monitor
  probe opened read-write connections every 2 seconds; each close detached
  the WAL inode the daemon was writing to. All scry reads returned a stale
  empty DB while the daemon appeared healthy. This lesson prevents the same
  root cause from being reintroduced in any new tool, probe, or migration
  script that accesses the DB from outside the daemon process.
applies: >
  writing any script or tool that reads a SQLite WAL-mode DB while a daemon
  may hold a persistent write connection, adding new health probes or
  migration scripts against scry's project.db, reviewing connection setup
  for SQLite tools, diagnosing "scry returns empty results despite daemon
  running"
seeded_questions:
  - "Why does the scry daemon write but reads return empty?"
  - "project.db-wal (deleted) in /proc/<pid>/fd"
  - "sqlite WAL file unlinked by external process"
  - "read-write connection deletes WAL on close"
  - "how to open sqlite without deleting WAL"
  - "mode=ro URI sqlite3 python"
  - "scry-db-health WAL deletion bug"
  - "sqlite last rw connection unlinks wal shm"
@scry.entry.end -->

# Lesson: another process's read-write SQLite connection deleted the daemon's WAL

## What happened

scry v0.44.0 included a health-check tool (`scry_db_health`) that opened a
read-write SQLite connection to `project.db` on every call. The
scry-health-monitor track called this tool every 2 seconds for 7 hours
(2026-12-15, 07:07Z–13:07Z). Every close of that connection was the last
read-write connection in that OS process to close a WAL-mode database.
SQLite interpreted that as "no more readers/writers in this process" and
unlinked `project.db-wal` and `project.db-shm` from the filesystem.

The daemon's fd still pointed to the WAL inode (the inode survived in
memory), so the daemon kept writing successfully. But every new connection
from any other process — MCP tools, agents, the health probe itself —
opened a fresh empty WAL inode and read a fully stale database. The result:
all scry queries returned empty results for the entire outage window.

## SQLite WAL reference-counting detail

SQLite WAL mode uses shared memory (`-shm`) to coordinate between
connections. The reference count is **per OS process**, not per connection.
When the last read-write connection in a process closes a WAL-mode database,
SQLite performs WAL teardown: it unlinks `-wal` and `-shm` from the
directory. If another process (like a daemon) still has the WAL fd open, the
unlink only removes the directory entry — the inode stays alive but
invisible. All new connections see an empty database until the daemon is
restarted.

## Detection

```bash
# From the host OS, check if the daemon's WAL fd is unlinked:
ls -la /proc/<daemon-pid>/fd | grep project.db-wal
# Shows: ".../project.db-wal (deleted)" if detached
```

If `(deleted)` appears, the daemon is writing to a ghost WAL. All external
readers see a stale DB. Fix: restart the daemon.

## Fix: use read-only connections for all non-daemon access

```python
# BAD: triggers WAL cleanup when last rw connection in process closes
import sqlite3
conn = sqlite3.connect("/path/to/project.db", timeout=30)

# GOOD: mode=ro never triggers WAL cleanup on close
conn = sqlite3.connect("file:/path/to/project.db?mode=ro", uri=True, timeout=10)
```

The `mode=ro` URI parameter opens the connection as read-only at the SQLite
VFS level. SQLite never lets a read-only connection be "the last read-write
connection", so it never performs WAL teardown on close.

**Rule:** Any tool, script, probe, or migration that is not the daemon
process must use `mode=ro` for all reads. The only write connection is the
daemon's own `get_db()` call. Everything else uses `get_db_readonly()`.

## Affected files in scry v0.44.0 → v0.45.0

- `src/scry/tools/scry_db_health.py` — switched from `get_db()` to
  `get_db_readonly()` (commit `aa58ede`)
- `src/scry/tools/scry_sql.py` — already used `get_db_readonly()` (not
  affected by this bug, but confirms the pattern)
- All test mocks in `test_db_health.py`, `test_repair.py`,
  `test_staleness.py` — updated to patch `get_db_readonly` and use
  `mode=ro` URI in fake connections

## Is v0.44.0 safe for MCP-only users?

If you use scry purely via MCP (no background health monitor, no periodic
probe), v0.44.0 is **likely safe in practice**: the WAL deletion only fires
when a read-write connection is opened and then closed as the last such
connection in its process. A single-shot MCP call closes after the tool
returns, but the daemon re-opens the WAL at next write. The outage
materialized because the health monitor ran **continuously** (2s interval),
so the daemon never got a chance to re-sync.

For any deployment where something polls `scry_db_health` or `scry_sql`
at high frequency in a persistent process, v0.44.0 is **unsafe**. Upgrade
to v0.45.0.
