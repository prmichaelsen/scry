<!-- @scry.entry
id: lesson.scry-daemon-zombie-double-fork~8a500989
kind: lesson
status: active
weight: 0.9
tags:
  - "topic:daemon"
  - "daemon"
  - "topic:zombie"
  - "zombie"
  - "topic:subprocess"
  - "subprocess"
  - "topic:double-fork"
  - "double-fork"
  - "scope:scry-daemon"
  - "scry-daemon"
summary: >
  When `_spawn_daemon()` used plain `subprocess.Popen`, the daemon became a
  direct child of the calling process. For short-lived callers (CLI
  `scry daemon start`) this was fine. For long-lived callers — specifically
  the `scry serve` MCP server, running for a full Claude session — the daemon
  stayed a child of the MCP server. When the daemon exited, the MCP server
  received SIGCHLD with SIG_DFL, which on Linux does NOT auto-reap children
  (SA_NOCLDWAIT/SIG_IGN is required). The daemon's exit status accumulated as
  a zombie until the MCP server session ended. Observed: zombie PID 1742249
  (v0.51.2), parent = scry serve MCP server. Fixed in v0.51.3 by double-fork:
  fork intermediate child → intermediate forks daemon → intermediate os._exit(0)
  → original waitpid(intermediate) → daemon reparented to init. Init always
  reaps. No zombie possible. Also: scry daemon zombie, serve-daemon zombie,
  subprocess Popen long-lived parent, SIGCHLD SIG_DFL Linux no-reap,
  SA_NOCLDWAIT, waitpid, double-fork daemon pattern, MCP server parent,
  connect_or_spawn zombie, _spawn_daemon, v0.51.3 fix, PPid=1 daemon.
rationale: >
  Prevents re-discovering why serve-daemon PIDs accumulate as zombies when
  spawned by long-lived MCP server sessions. The fix is in
  src/scry/daemon/client.py _spawn_daemon() since v0.51.3 (commit 88b2545).
applies: >
  investigating zombie serve-daemon PIDs, diagnosing why daemon restarted but
  old PID shows State=Z, debugging _spawn_daemon behavior, reviewing daemon
  spawn code, debugging MCP server child process accumulation
seeded_questions:
  - "Why is scry serve-daemon a zombie?"
  - "Why does scry daemon show State: Z?"
  - "scry daemon zombie not reaped"
  - "SIGCHLD SIG_DFL Linux does not reap children"
  - "double-fork daemon pattern Python"
  - "subprocess Popen zombie long-lived parent"
  - "serve-daemon zombie MCP server parent"
  - "_spawn_daemon zombie fix"
@scry.entry.end -->

# Lesson: `_spawn_daemon()` single-fork causes zombie under long-lived MCP server

## What happened

PID 1742249 (`scry serve-daemon`, v0.51.2) was sent SIGTERM at ~17:57Z
on 2026-12-15 and exited normally. Its exit status accumulated as a
zombie (State: Z) in the process table because its parent — a `scry serve`
MCP server process — never called `waitpid()`.

The zombie was confirmed in the wake report at
[agent/runtime/tracks/scry-worker/reports/2026-12-15T18-00-12Z-wake-daemon-restart-n1.md](/agent/runtime/tracks/scry-worker/reports/2026-12-15T18-00-12Z-wake-daemon-restart-n1.md).

## Root cause

`_spawn_daemon()` in `src/scry/daemon/client.py` used `subprocess.Popen`
without a double-fork:

```python
# pre-v0.51.3 (vulnerable)
subprocess.Popen(
    [sys.executable, "-m", "scry", "serve-daemon"],
    start_new_session=True,
    ...
)
```

`start_new_session=True` calls `setsid()` in the child to detach from the
parent's controlling terminal and process group. It does NOT change the
parent-child relationship for SIGCHLD/waitpid purposes. The daemon is
still a direct child of the calling process.

**For short-lived callers** (CLI `scry daemon start`): caller exits in
milliseconds → daemon reparented to init → init reaps it on exit. Fine.

**For long-lived callers** (`scry serve` MCP server, running for an entire
Claude session): daemon stays a child of the MCP server. When daemon exits:

1. Kernel sends SIGCHLD to MCP server
2. MCP server SIGCHLD handler = SIG_DFL (default)
3. SIG_DFL for SIGCHLD on Linux = ignore the signal BUT keep the zombie
   (this is a common misconception — SIG_DFL does NOT auto-reap)
4. Auto-reaping requires `signal.signal(signal.SIGCHLD, signal.SIG_IGN)`
   or `SA_NOCLDWAIT` flag — neither is set in `scry serve`
5. Zombie accumulates until MCP server exits

## Fix: double-fork (v0.51.3, commit 88b2545)

```
calling process (MCP server or CLI)
   fork()
   └── intermediate child
          setsid()
          Popen(serve-daemon)  ← daemon is child of intermediate
          os._exit(0)          ← exits in microseconds
   waitpid(intermediate)      ← calling process reaps intermediate
   # daemon's parent is now gone → reparented to init by kernel
   # init always reaps → no zombie possible
```

```python
# v0.51.3 (fixed)
intermediate_pid = os.fork()
if intermediate_pid == 0:
    os.setsid()
    subprocess.Popen(
        [sys.executable, "-m", "scry", "serve-daemon"],
        start_new_session=True, ...
    )
    os._exit(0)
else:
    os.waitpid(intermediate_pid, 0)
```

Windows fallback: `os.fork` absent → single-fork retained (zombie
accumulation is not an issue on Windows).

## Verification

After fix, all spawned daemons confirm PPid=1 in `/proc/<pid>/status`
and hold `FLOCK ADVISORY WRITE <pid> ...` in `/proc/locks`.
