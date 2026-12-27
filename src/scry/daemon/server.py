"""scry shared-daemon server — DaemonServer (A1 + A2).

Exactly one daemon per project.  On start:
  1. Acquire fcntl.flock(LOCK_EX|LOCK_NB) on daemon.lock (A1 §2.2).
     Kernel releases the lock automatically when the process dies, so
     kill -9 leaves no stale lock.
  2. Conditional SHM deletion: delete the WAL-index SHM only when the
     WAL is absent or empty (stale SHM from SIGKILL'd daemon).
     Unconditional deletion was v0.44.0 bug — it caused a split-brain:
     another process opening the DB during the startup window got its
     own fresh SHM without the daemon's registered writer, then
     checkpoint-truncated the WAL from under the daemon.
  3. Open the write connection early (before migrations and catch-up
     scan).  Keeping _write_conn open during startup prevents any
     other OS process from becoming "the last WAL reader/writer" and
     triggering a WAL cleanup that would invalidate the daemon's state.
  4. Run migrations on the write connection.
  5. Bind the Unix socket early so clients can reach the daemon
     immediately (even during the catch-up scan).  During the scan
     the daemon is in "scanning" state: ping always succeeds; surface
     and sink return a scanning error so callers can retry.
  6. Start ScryWatcher (owns live-indexing; C4) BEFORE catch-up scan.
     This ensures inotify watches are live immediately at startup, so
     health-probe canary writes are indexed within seconds even while
     the catch-up scan is still running.
  7. Mark scanning=False — write operations are now available.
  8. Catch-up scan: index any files changed while the daemon was down
     (A1 §2.1 / FR12).  Runs in a background thread with its own
     connection (wal_autocheckpoint=0) so it does not block the watcher.

Supported methods (all via Unix-socket JSON protocol):
  ping    → {version, pid}
  surface → runs service.surface.surface() with write conn
  sink    → runs service.sink.sink() with write conn

Thread-safety notes
-------------------
_write_conn is shared across handler threads and must only be used while
_write_lock is held.  get_db() now uses check_same_thread=False so the
connection can be passed between threads; the lock serialises access.

Shutdown safety
---------------
_handle_signal calls stop() then os._exit(0).  Using os._exit() bypasses
Python's interpreter-teardown sequence, which previously caused two races:
  1. atexit / __del__ finalizers triggered extra WAL checkpoints after the
     main checkpoint in stop() completed.
  2. Python GC killed daemon threads holding open write transactions,
     leaving the WAL inconsistent.
os._exit() terminates cleanly after stop() has already checkpointed and
closed all managed connections.

v0.46.0 — running-daemon WAL truncation fixes
----------------------------------------------
Root cause: start() unconditionally deleted the SHM, then opened
_write_conn only after the catch-up scan.  Any external read-write
process opening the DB during that window got a fresh SHM without the
daemon's writer registration, could checkpoint+truncate the WAL, and
produced the WAL=0-bytes/SHM-mxFrame=225 split-brain observed on
2026-12-15T14Z.  Three-part fix:
  (a) Conditional SHM deletion: only delete when WAL is absent/empty.
  (b) Early _write_conn: opened before any other connection so the
      daemon always has a registered writer in the shared SHM.
  (c) Self-heal: _dispatch() catches disk I/O error and reconnects
      _write_conn (closes + deletes SHM + reopens) so the daemon
      recovers without a manual restart.
  (d) SIGTERM improvement: busy_timeout=500ms before the shutdown
      checkpoint prevents a 20-30 s hang on a corrupted WAL.
"""
from __future__ import annotations

import faulthandler
import fcntl
import json
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scry import __version__
from scry.config import get_db, get_db_path, get_heartbeat_path, get_project_root
from scry.daemon.client import get_daemon_lock_path, get_daemon_sock_path
from scry.service.migration import run_migrations
from scry.service.watcher import ScryWatcher

# How often the daemon writes the watcher heartbeat (seconds).
WATCHER_HEARTBEAT_INTERVAL_SECS: int = 30


def _shm_has_other_openers(shm_path: Path) -> bool:
    """Return True if any other OS process has *shm_path* open.

    Scans ``/proc/<pid>/fd`` symlinks (Linux only).  Returns ``False``
    on non-Linux platforms or if the scan raises any exception, so the
    caller degrades safely to "assume no other openers."

    Used to guard the pre-startup SHM deletion in :meth:`DaemonServer.start`:
    we only delete the stale SHM when no process still holds an fd to it.
    Deleting while another process holds an fd confuses that process's
    SQLite connection (it still writes to the now-unlinked inode while the
    daemon creates a new SHM inode — the two become out of sync).
    """
    proc = Path("/proc")
    if not proc.exists():
        return False
    if not shm_path.exists():
        return False

    my_pid = os.getpid()
    # /proc/<pid>/fd links are always fully resolved.  The DB path is often
    # reached through a symlink (reflection: .scry -> agent/drivers/@local/scry),
    # so compare the resolved path.
    shm_str = os.path.realpath(str(shm_path))

    for pid_dir in proc.iterdir():
        try:
            pid = int(pid_dir.name)
        except ValueError:
            continue
        if pid == my_pid:
            continue
        fd_dir = pid_dir / "fd"
        try:
            for fd_link in fd_dir.iterdir():
                try:
                    target = os.readlink(fd_link)
                    if shm_str in target:
                        return True
                except OSError:
                    continue
        except (OSError, PermissionError):
            continue

    return False


def _unlink_shm_if_unshared(shm_path: Path) -> bool:
    """Unlink the WAL-index *shm_path* only when no other process holds it.

    SQLite keys the wal-index by path.  Unlinking it while another process
    (a dispatcher write, a ``scry serve`` reader, an ad-hoc probe) still has
    it mapped leaves that process on the old inode while the next opener
    creates a new one: two wal-indexes over one WAL, which corrupts the DB
    and ends in SIGBUS inside SQLite writes.  Returns True when the file was
    removed or already absent, False when it was left in place.
    """
    try:
        if _shm_has_other_openers(shm_path):
            print(
                f"[scry daemon] leaving {shm_path.name} in place: another "
                "process has it open",
                file=sys.stderr,
                flush=True,
            )
            return False
        shm_path.unlink(missing_ok=True)
    except Exception:
        return False
    return True


class _HeartbeatThread(threading.Thread):
    """Background thread that writes a heartbeat timestamp on a fixed interval.

    The daemon starts one of these; consumers (scry_db_health, scry_sql,
    scry_grep) read the heartbeat file and report stale status when it has
    not been updated for > STALE_THRESHOLD_SECS seconds.

    Writing runs in a daemon thread so it does not delay os._exit().
    Uses a threading.Event for sleep interruption: stop() sets the event,
    which wakes the sleeping thread immediately instead of waiting out the
    full interval.
    """

    def __init__(
        self,
        heartbeat_path: "Path",
        interval_secs: int = WATCHER_HEARTBEAT_INTERVAL_SECS,
    ) -> None:
        super().__init__(name="scry-heartbeat", daemon=True)
        self._path = heartbeat_path
        self._interval = interval_secs
        self._stop_event = threading.Event()

    def run(self) -> None:
        # Write once immediately on start, then every _interval seconds.
        self._write()
        while not self._stop_event.wait(self._interval):
            self._write()

    def _write(self) -> None:
        try:
            ts = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(ts, encoding="utf-8")
        except Exception:
            pass  # Never crash the daemon over a heartbeat write failure.

    def stop(self) -> None:
        self._stop_event.set()


def _enable_fatal_signal_log() -> bool:
    """Dump thread stacks to stderr on fatal signals; return True if enabled.

    faulthandler.enable() is idempotent.  It never raises into the daemon: a
    stderr without a usable file descriptor leaves the diagnostic off.
    """
    try:
        faulthandler.enable(file=sys.stderr, all_threads=True)
        return faulthandler.is_enabled()
    except Exception:
        return False


class DaemonServer:
    """The scry daemon process.  Run via `scry serve-daemon`.

    Not re-entrant; create one instance per process.
    """

    def __init__(
        self,
        project_root: Path | None = None,
        db_path: Path | None = None,
    ) -> None:
        self._project_root = project_root or get_project_root()
        self._db_path = db_path or get_db_path(self._project_root)
        self._sock_path = get_daemon_sock_path(self._project_root)
        self._lock_path = get_daemon_lock_path(self._project_root)

        self._lock_fd: "int | None" = None
        self._write_conn = None
        # Serialise all _write_conn access across handler threads.
        self._write_lock = threading.Lock()
        self._watcher: ScryWatcher | None = None
        self._server_sock: socket.socket | None = None
        self._stopped = False
        # True during the catch-up scan — write methods return a scanning
        # error so clients can retry.  Set to False once the scan completes
        # and the write connection is open.
        self._scanning = False
        # Track live handler threads so stop() can drain them before
        # closing _write_conn.
        self._active_handlers: set[threading.Thread] = set()
        self._active_handlers_lock = threading.Lock()
        # Heartbeat thread — started in start(), stopped in stop().
        self._heartbeat_thread: "_HeartbeatThread | None" = None
        # Serve thread — accept loop started early so clients can reach
        # the daemon during the catch-up scan.
        self._serve_thread: "threading.Thread | None" = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Acquire lock, migrate, bind socket early, catch-up scan, serve."""
        self._acquire_lock()

        # Pre-startup: delete stale WAL-index SHM if it exists and no other
        # process has it open.
        #
        # Why: a previous daemon killed with SIGKILL (bypassing stop()) may
        # have left a stale on-disk SHM with mxFrame > 0 while the WAL
        # file is empty or absent.  When the new daemon opens the DB,
        # SQLite reads the stale SHM and returns "disk I/O error" for any
        # reader that tries to replay the non-existent WAL frames.
        #
        # Deleting the SHM here, before migrations open the DB, guarantees
        # SQLite creates a fresh SHM on open.  Any valid WAL content is
        # recovered from the WAL file itself; if the WAL is also empty
        # (the normal case after a clean checkpoint + shutdown), the DB
        # opens cleanly.
        #
        # Guard: skip deletion when another process still has the SHM file
        # open.  Deleting while another reader holds an fd causes that
        # process to continue writing into the now-unlinked inode while the
        # new daemon creates a fresh SHM inode — the two diverge and the
        # reader's connection silently loses WAL coordination, eventually
        # causing "disk I/O error" on its next access.  When other openers
        # exist the SHM is not stale (they are actively using it), so the
        # deletion is both unnecessary and harmful.
        #
        # stop() already does this on graceful exit.  This call covers the
        # SIGKILL / crash / os._exit-before-stop path.
        shm_path = Path(str(self._db_path) + "-shm")
        _unlink_shm_if_unshared(shm_path)

        # Open write connection EARLY — before migrations and catch-up scan.
        #
        # With _write_conn open, the daemon has a registered writer in the
        # shared SHM for the ENTIRE startup sequence.  An external read-write
        # process opening the DB during migrations or the catch-up scan will
        # see the daemon's writer registration and cannot safely truncate the
        # WAL (SQLite requires all readers to have passed mxFrame before a
        # TRUNCATE checkpoint can proceed).
        #
        # Previously _write_conn was opened AFTER the catch-up scan, leaving
        # a multi-second window where an external read-write process could
        # checkpoint+truncate the WAL and produce the WAL=0-bytes/SHM-
        # mxFrame=225 "disk I/O error" state observed on 2026-12-15T14Z
        # (the fix in v0.44.0 guarded startup but not this window).
        self._write_conn = get_db(self._db_path)

        # Run migrations on the write connection (avoids a second connection).
        run_migrations(conn=self._write_conn)

        # Checkpoint the WAL before the catch-up scan starts.
        #
        # Any committed scan progress from the PREVIOUS daemon session lives
        # in the WAL file.  A RESTART checkpoint writes those frames into the
        # main DB file so the catch-up scan's connection sees the full
        # mtime_cache when it reads scry__file — preventing an unnecessary
        # cold scan on restart.
        #
        # RESTART (vs PASSIVE): we're at startup before any reader is active,
        # so no WAL frames should be blocked.  RESTART also resets the WAL
        # write position to frame 0, keeping the WAL file small for the new
        # session.
        #
        # The checkpoint is best-effort: if it fails (e.g. the WAL file is
        # absent or the DB is in an unexpected state) we log and continue —
        # the catch-up scan will just re-index more files than necessary, not
        # corrupt anything.
        try:
            rc, log_pages, ckpt_pages = self._write_conn.execute(
                "PRAGMA wal_checkpoint(RESTART)"
            ).fetchone()
            print(
                f"[scry daemon] startup WAL checkpoint: "
                f"rc={rc} log={log_pages} checkpointed={ckpt_pages}",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:
            print(
                f"[scry daemon] startup WAL checkpoint failed (non-fatal): {exc}",
                file=sys.stderr,
                flush=True,
            )

        # Bind the socket before the catch-up scan so clients can connect
        # immediately (e.g. connect_or_spawn's ping waits only 10 s).
        # During the scan, write methods (surface, sink) return a scanning
        # error; ping always succeeds.
        self._scanning = True
        self._bind_socket()

        # Register signal handlers before starting the serve thread.
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        # SIGUSR1 → dump all thread stacks to stderr.  No ptrace needed
        # (unlike py-spy --pid which is blocked by ptrace restrictions).
        # Usage: kill -USR1 <daemon-pid>  — output appears in daemon log.
        # Added in v0.51.4 to diagnose steady-state CPU spikes.
        faulthandler.register(signal.SIGUSR1, all_threads=True)
        # Fatal signals (SIGSEGV, SIGBUS, SIGABRT, SIGFPE, SIGILL) kill the
        # process with no Python-level handler and, without this, no line in
        # daemon.log.  Enabling faulthandler writes the thread stacks to stderr
        # (the daemon log) first, so a silent exit becomes attributable.
        _enable_fatal_signal_log()

        # Start the accept loop in a background thread while the scan runs.
        self._serve_thread = threading.Thread(
            target=self._accept_loop,
            daemon=False,
            name="scry-serve",
        )
        self._serve_thread.start()

        # Start watcher BEFORE catch-up scan so inotify watches are live
        # from daemon startup.  Health-probe canary writes (and any other
        # file changes) are indexed within seconds even while the catch-up
        # scan is still running in the background.
        self._watcher = ScryWatcher(
            project_root=self._project_root,
            db_path=self._db_path,
        )
        # run_cold_scan=False: catch-up will run below.
        self._watcher.start(run_cold_scan=False)

        # Start heartbeat thread — writes .scry/runtime/watcher_heartbeat
        # every WATCHER_HEARTBEAT_INTERVAL_SECS seconds so consumers can
        # detect a stale (stopped) watcher.
        hb_path = get_heartbeat_path(self._project_root)
        self._heartbeat_thread = _HeartbeatThread(hb_path)
        self._heartbeat_thread.start()

        # Mark ready — write methods are now available.
        self._scanning = False

        # Catch-up scan: index files changed while daemon was down.
        # Runs in a background thread with its own connection so it does
        # not block event delivery by the watcher.
        _scan_thread = threading.Thread(
            target=self._catch_up_scan_background,
            daemon=True,
            name="scry-catchup",
        )
        _scan_thread.start()

        # Block until stop() is called (the serve thread runs until then).
        if self._serve_thread is not None:
            self._serve_thread.join()

        # Serve thread exited without a signal (SIGTERM/SIGINT would have
        # called os._exit before we could unblock here).  Log the unexpected
        # exit so daemon.log captures the event, then shut down cleanly.
        print(
            "[scry daemon] serve thread exited (non-signal path) — "
            "initiating shutdown",
            file=sys.stderr,
            flush=True,
        )
        self.stop()
        os._exit(0)

    def stop(self) -> None:
        """Clean shutdown: drain handlers, checkpoint WAL, close conns, release lock."""
        if self._stopped:
            return
        self._stopped = True

        if self._heartbeat_thread is not None:
            self._heartbeat_thread.stop()
            self._heartbeat_thread = None

        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None

        # Drain active handler threads before touching _write_conn.
        # Handlers that are mid-dispatch (holding _write_lock) will finish
        # their current operation and release the lock.  We wait up to 5 s;
        # any stragglers are abandoned (os._exit follows stop()).
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with self._active_handlers_lock:
                if not self._active_handlers:
                    break
            time.sleep(0.05)

        if self._write_conn is not None:
            with self._write_lock:
                # Checkpoint the WAL before closing so the main DB file is
                # consistent.  RESTART mode: writes all committed frames back
                # to the main DB and resets the WAL write position.  This
                # leaves the DB in a clean, non-corrupted state even if
                # concurrent reader connections prevent a full TRUNCATE.
                #
                # Set a short busy_timeout (500 ms) BEFORE the checkpoint.
                # With an empty or corrupt WAL, wal_checkpoint(RESTART) can
                # block for 20–30 s waiting for reader locks that will never
                # be released (observed 2026-12-14Z).  500 ms is enough for
                # normal contention; on a corrupt WAL, the checkpoint will
                # fail quickly (OperationalError) and we fall through to close.
                try:
                    self._write_conn.execute("PRAGMA busy_timeout = 500")
                except Exception:
                    pass
                try:
                    self._write_conn.execute("PRAGMA wal_checkpoint(RESTART)")
                except Exception:
                    pass
                try:
                    self._write_conn.close()
                except Exception:
                    pass
            self._write_conn = None

        # Delete the WAL-index SHM file after closing all connections.
        #
        # Why: os._exit(0) is called after stop() to bypass Python's
        # interpreter-teardown sequence (see module docstring).  os._exit()
        # calls _exit() directly; the kernel cleans up mmaps, but dirty
        # pages in the MAP_SHARED SHM mmap may be flushed asynchronously.
        # The next daemon start can read stale on-disk SHM with mxFrame > 0
        # while the WAL file is empty (0 bytes) — SQLite returns
        # "disk I/O error" for any reader that tries to replay the
        # non-existent WAL frames.
        #
        # Deleting the SHM after close() guarantees the next daemon creates
        # a fresh SHM with correct mxFrame=0.  SQLite always recreates the
        # SHM when the WAL-mode DB is opened.  The WAL file (if still
        # present) is re-read on open; since we checkpointed above, it is
        # either empty or clean.
        shm_path = Path(str(self._db_path) + "-shm")
        _unlink_shm_if_unshared(shm_path)

        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except Exception:
                pass
            self._server_sock = None

        # Remove socket file.
        try:
            self._sock_path.unlink(missing_ok=True)
        except Exception:
            pass

        # Wait for the accept loop thread to exit (it breaks on OSError
        # when _server_sock is closed above).
        if self._serve_thread is not None and self._serve_thread.is_alive():
            self._serve_thread.join(timeout=3.0)
            self._serve_thread = None

        # Release flock (also released automatically by OS on process exit).
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            except Exception:
                pass
            self._lock_fd = None

    # ------------------------------------------------------------------
    # Private: self-heal
    # ------------------------------------------------------------------

    def _reconnect_write_conn(self) -> None:
        """Close _write_conn, delete the stale SHM, and reopen.

        Call only while holding _write_lock.  Recovers from the
        WAL=0-bytes/SHM-mxFrame>0 split-brain that causes
        ``disk I/O error`` for all readers.

        Steps:
          1. Close the current (broken) _write_conn.
          2. Delete the WAL-index SHM so the next open gets a fresh one
             with the correct mxFrame.
          3. Reopen via get_db() — SQLite recreates the SHM automatically.
        """
        # Close the broken connection first.
        if self._write_conn is not None:
            try:
                self._write_conn.close()
            except Exception:
                pass
            self._write_conn = None

        # Delete the stale SHM so the next open rebuilds it correctly.
        shm_path = Path(str(self._db_path) + "-shm")
        _unlink_shm_if_unshared(shm_path)

        # Reopen write connection — SQLite recreates the SHM.
        try:
            self._write_conn = get_db(self._db_path)
            print(
                "[scry daemon] _write_conn reconnected after disk I/O error",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:
            print(
                f"[scry daemon] FATAL: failed to reconnect _write_conn: {exc}",
                file=sys.stderr,
                flush=True,
            )

    # ------------------------------------------------------------------
    # Private: lock acquisition
    # ------------------------------------------------------------------

    def _acquire_lock(self) -> None:
        """fcntl.flock(LOCK_EX | LOCK_NB) — fails fast if already held."""
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._lock_path), os.O_CREAT | os.O_WRONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except IOError:
            os.close(fd)
            raise RuntimeError(
                f"Another scry daemon is already running for this project "
                f"(lock: {self._lock_path}). "
                "Use `scry daemon stop` to stop the existing daemon."
            )
        # Write PID for diagnostics (not used for stale-pid detection
        # — the flock is the authoritative lock).
        # Truncate first: a shorter pid written over a longer one left the old
        # digits behind, and `daemon stop` then signalled the wrong number.
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        os.fsync(fd)
        self._lock_fd = fd

    # ------------------------------------------------------------------
    # Private: catch-up scan
    # ------------------------------------------------------------------

    def _catch_up_scan(self) -> None:
        """Index all files changed while the daemon was down (FR12).

        Uses _write_conn directly (no extra connection opened).  Opening a
        second read-write connection here would participate in the WAL-index
        SHM and, on close, could checkpoint+truncate the WAL — the mechanism
        that caused the 2026-12-15T14Z running-daemon outage.  Since
        _scanning=True, no handler thread can concurrently use _write_conn,
        so we access it directly (no lock needed during this phase).

        Retained for compatibility; prefer _catch_up_scan_background for new
        startup flows where the watcher must be live before the scan runs.
        """
        from scry.service.surface import surface
        try:
            result = surface(self._write_conn, force=False)
            indexed = result.get("markers_indexed", 0)
            scanned = result.get("files_scanned", 0)
            if scanned > 0:
                print(
                    f"[scry daemon] catch-up scan: {scanned} files, "
                    f"{indexed} markers indexed",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception as exc:
            # Rollback on failure so _write_conn is in a clean state.
            try:
                self._write_conn.rollback()
            except Exception:
                pass
            print(
                f"[scry daemon] catch-up scan failed (non-fatal): {exc}",
                file=sys.stderr,
            )

    def _catch_up_scan_background(self) -> None:
        """Index files changed while the daemon was down (FR12) — background variant.

        Runs in a background thread with its own DB connection so the watcher
        can be live before the scan completes.  The existing _catch_up_scan
        relies on _scanning=True to prevent concurrent _write_conn access; this
        variant uses a separate connection instead.

        WAL checkpoint safety: the second connection sets
        ``wal_autocheckpoint=0`` to prevent it from triggering an automatic
        WAL checkpoint+truncate when it closes.  _write_conn remains the
        authoritative WAL registrant; the scan connection is a short-lived
        writer that closes cleanly after the scan finishes.
        """
        from scry.service.surface import surface
        from scry.config import get_db
        conn = None
        try:
            conn = get_db(self._db_path)
            # Disable auto-checkpoint: prevents this connection from truncating
            # the WAL (the 2026-12-15T14Z outage mechanism) when it closes.
            conn.execute("PRAGMA wal_autocheckpoint = 0")
            result = surface(conn, force=False)
            indexed = result.get("markers_indexed", 0)
            scanned = result.get("files_scanned", 0)
            if scanned > 0:
                print(
                    f"[scry daemon] catch-up scan (bg): {scanned} files, "
                    f"{indexed} markers indexed",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception as exc:
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:
                pass
            print(
                f"[scry daemon] catch-up scan failed (non-fatal): {exc}",
                file=sys.stderr,
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Private: Unix socket server
    # ------------------------------------------------------------------

    def _bind_socket(self) -> None:
        """Create the Unix socket, bind, and start listening.

        Called early in start() — before the catch-up scan — so that
        connect_or_spawn() callers can reach the daemon immediately via
        ping.  Write methods (surface, sink) remain unavailable until
        _scanning is set to False after the scan completes.
        """
        self._sock_path.parent.mkdir(parents=True, exist_ok=True)
        # Remove stale socket file (left by an unclean shutdown).
        try:
            self._sock_path.unlink(missing_ok=True)
        except Exception:
            pass

        self._server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server_sock.bind(str(self._sock_path))
        self._server_sock.listen(16)
        self._server_sock.settimeout(1.0)  # so we can check _stopped periodically

        print(
            f"[scry daemon] listening on {self._sock_path} (pid {os.getpid()})",
            file=sys.stderr,
            flush=True,
        )

    def _accept_loop(self) -> None:
        """Accept connections and dispatch them to handler threads.

        Runs in a background thread started before the catch-up scan.
        Exits when _stopped is True or the server socket is closed.
        """
        while not self._stopped:
            try:
                client_sock, _ = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError as _accept_exc:
                if not self._stopped:
                    # Unexpected socket error — log before exiting.
                    # When _stopped is True the socket was closed intentionally
                    # by stop(); that is not an error.
                    import traceback as _tb
                    print(
                        f"[scry daemon] accept loop OSError — serve thread"
                        f" exiting: {_accept_exc}\n"
                        + _tb.format_exc(),
                        file=sys.stderr,
                        flush=True,
                    )
                break
            # Handle each client in a thread to avoid blocking the server.
            t = threading.Thread(
                target=self._handle_client,
                args=(client_sock,),
                daemon=True,
            )
            with self._active_handlers_lock:
                self._active_handlers.add(t)
            t.start()

    def _handle_client(self, client_sock: socket.socket) -> None:
        """Read one request, dispatch, write one response."""
        try:
            data = b""
            with client_sock:
                client_sock.settimeout(30.0)
                while b"\n" not in data:
                    chunk = client_sock.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                line = data.split(b"\n", 1)[0].decode()
                request = json.loads(line)
                response = self._dispatch(request)
                client_sock.sendall((json.dumps(response) + "\n").encode())
        except Exception as exc:
            try:
                resp = json.dumps({"ok": False, "error": str(exc)}) + "\n"
                client_sock.sendall(resp.encode())
            except Exception:
                pass
        finally:
            with self._active_handlers_lock:
                self._active_handlers.discard(threading.current_thread())

    def _dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        method = request.get("method", "")
        params = request.get("params") or {}
        try:
            if method == "ping":
                return {
                    "ok": True,
                    "result": {
                        "version": __version__,
                        "pid": os.getpid(),
                        "scanning": self._scanning,
                    },
                }

            # Write methods require the catch-up scan to have completed
            # and the write connection to be open.
            if self._scanning and method in ("surface", "sink"):
                return {
                    "ok": False,
                    "scanning": True,
                    "error": (
                        "daemon is running a catch-up scan; "
                        "write operations are not yet available. "
                        "Retry in a few seconds."
                    ),
                }

            # Guard: reject write-method calls that arrive during shutdown.
            # Without this, a handler thread that slips past the drain window
            # in stop() tries to use _write_conn after it has been closed,
            # or blocks forever on _write_lock after stop() already released it.
            if self._stopped and method in ("surface", "sink"):
                return {"ok": False, "error": "daemon is shutting down"}

            elif method == "surface":
                from scry.service.surface import surface
                # Timeout acquire avoids permanent thread pile-up: if the write
                # lock is held for > 30 s the caller gets an error rather than
                # an indefinitely blocked connection.  30 s matches the write
                # connection's busy_timeout so the two are consistent.
                if not self._write_lock.acquire(timeout=30.0):
                    return {
                        "ok": False,
                        "error": "write lock timeout; daemon may be overloaded",
                    }
                try:
                    result = surface(
                        self._write_conn,
                        force=params.get("force", False),
                        path=params.get("path"),
                    )
                except sqlite3.OperationalError as exc:
                    if "disk I/O error" in str(exc):
                        # WAL/SHM split-brain: attempt self-heal before giving up.
                        self._reconnect_write_conn()
                    raise
                finally:
                    self._write_lock.release()
                return {"ok": True, "result": result}

            elif method == "sink":
                from scry.service.sink import sink
                if not self._write_lock.acquire(timeout=30.0):
                    return {
                        "ok": False,
                        "error": "write lock timeout; daemon may be overloaded",
                    }
                try:
                    result = sink(
                        self._write_conn,
                        then_surface=params.get("then_surface", False),
                        project_root=self._project_root,
                    )
                except sqlite3.OperationalError as exc:
                    if "disk I/O error" in str(exc):
                        self._reconnect_write_conn()
                    raise
                finally:
                    self._write_lock.release()
                return {"ok": True, "result": result}

            else:
                return {"ok": False, "error": f"unknown method: {method!r}"}

        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Signal handlers
    # ------------------------------------------------------------------

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        print(
            f"[scry daemon] received signal {signum}, shutting down",
            file=sys.stderr,
        )
        self.stop()
        # Use os._exit() instead of sys.exit() to bypass Python's
        # interpreter-teardown sequence.  sys.exit() raises SystemExit, which
        # triggers atexit handlers, GC finalizers, and module-level cleanup —
        # all of which can kick off extra WAL checkpoints or SQLite operations
        # after stop() has already closed the managed connections, leaving the
        # WAL in an inconsistent state.  os._exit() terminates immediately
        # once stop() has cleanly checkpointed and closed everything.
        os._exit(0)
