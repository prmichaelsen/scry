<!-- @scry.entry
id: lesson.scry-restart-already-resumes-wal-unbounded~2f2c4541
kind: lesson
status: active
weight: 0.7
tags: ["scope:daemon", "topic:cold-scan", "cold-scan", "topic:wal", "wal", "resume", "restart"]
summary: >
  A scry daemon restart does NOT repeat the full scan: surface() commits every 50 files and
  skips files whose stored mtime matches disk. Measured on a copy of the reflection index
  (2026-12-15): up-to-date catch-up 14 s; a cold scan SIGKILLed at 120 s kept 14,000 files,
  and the rerun skipped them. The real cost was the catch-up connection's wal_autocheckpoint=0:
  353 MB of WAL after 2 min, slowing reads and crash recovery. Fixed by a PASSIVE checkpoint
  every 20 batches (WAL 43 MB). The "40-minute cold scan" in earlier reports was most likely
  back-to-back periodic rescans (fixed in 0.52.4 stat-sweep), not a cold scan.
  Also: resumable scan, cold scan repeats after restart, catch-up scan, wal_autocheckpoint,
  wal_checkpoint PASSIVE, WAL growth, mtime skip, batch commit, restart-to-idle time.
rationale: >
  Stops a future wake from rebuilding a "resumable scan" feature that already exists, and
  records the measurements and the harness method.
applies: investigating slow daemon restart, claiming a scan repeats after restart, touching wal_autocheckpoint or surface() batch commits
seeded_questions:
  - "Does a scry daemon restart redo the full cold scan?"
  - "How long does catch-up take on an up-to-date reflection index?"
  - "Why did the scry WAL grow to hundreds of MB during a scan?"
  - "scry cold scan resume after kill"
@scry.entry.end -->

# Restart already resumes; the WAL was the cost

Harness: copy index with sqlite backup API to /tmp, run `surface(conn, project_root=reflection)` with
`wal_autocheckpoint=0` (daemon catch-up settings), `nice -n 10`; SIGKILL for the kill case.

| Case                                          | Result                                   |
|-----------------------------------------------|------------------------------------------|
| Up-to-date copy, one surface()                | 13.9 s, 27,833 of 27,855 skipped         |
| Empty index, SIGKILL at 120 s (before fix)    | 13,900 files durable, WAL 353 MB         |
| Same (after PASSIVE checkpoint, a7b0f47)      | 14,000 files durable, WAL 43 MB          |
| Rerun to completion on the killed index       | 382 s, 18,194 skipped, rest indexed      |

Full cold scan on an idle box is about 8 minutes, not 40. The 38-minute 99% CPU daemons seen under
0.51.3 were most likely periodic rescans running back to back, not a cold scan; daemon stderr was
not captured then, so this is inference. Startup never deletes the WAL (only the SHM).

Open: on 2026-12-15 20:40Z pid 2406006 was found with its WAL unlinked at startup (fd "(deleted)").
Cause not established here; consistent with another process closing as last connection against a
different SHM inode after the startup SHM unlink.
