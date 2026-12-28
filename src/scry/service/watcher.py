"""scry watcher daemon — file events → DB writes.

Implements: 150ms debounce, lock-file primary election, cold scan on
promotion, soft/hard delete semantics, binary-file skip, symlink-target
observers (DR11).

Serial-writer architecture (v0.30.0):
  File events are debounced then enqueued into ``_write_queue``.  A single
  background thread (``_writer_loop``) drains the queue using ONE persistent
  connection.  This eliminates the WAL write-lock contention that caused
  silent event drops when 100+ files were modified in rapid succession: the
  old approach spawned one ``threading.Timer`` callback per event, each
  opening its own ``get_db()`` connection.  Under load some writes timed out
  (``OperationalError: database is locked``) and were silently dropped.

  Priority queue (v0.40.0):
  The write queue is a ``PriorityQueue``.  Rescan and sentinel events have
  priority 0; modify/delete/subtree_delete have priority 1.  When an inotify
  overflow triggers a rescan, the rescan event jumps ahead of any pending
  modify events and runs within seconds of the overflow signal.  The writer
  loop then processes the remaining modify events normally (most are fast
  no-ops: the rescan already updated their mtime in the DB, so
  ``reindex_file`` writes the updated mtime and returns quickly).  This
  replaces the v0.39.0 "skip-modify-when-rescan-pending" approach, which
  caused the rescan to re-index all files missed during the skip window
  (200–1 500 files at ~10 ms each = 2–15 s stall that exceeded the 120 s
  canary window).

  Connection recovery on write errors (v0.41.0):
  When ``reindex_file`` raises (e.g. ``OperationalError: database is
  locked``), the ``except`` block now calls ``conn.rollback()`` before
  logging.  Without this, the Python sqlite3 connection is left with an
  uncommitted implicit transaction; subsequent writes on the same connection
  silently succeed as DML but never commit, so the index stops updating
  until the daemon is restarted.  If ``rollback()`` itself fails the
  connection is closed and reopened.

  Conditional index heartbeat (v0.41.0):
  ``_write_index_heartbeat()`` is now only called for modify events when
  ``reindex_file`` returned at least one doc marker.  The unconditional call
  created a feedback loop: the heartbeat file itself triggers a modify event
  → ``reindex_file`` finds no markers → heartbeat written again → new event
  → repeat.  Under sustained write load this saturated the write queue with
  no-op events and crowded out real indexing work.

  Filename exclusion (v0.34.0):
  High-frequency operational files that never carry @scry.entry markers (e.g.
  dispatch-skip-count.txt, gate-log.jsonl) are excluded from the write queue
  via ``ScryWatcher._exclude_filenames``.  Loaded from config.toml
  ``[watch] exclude_filenames``.  On multi-agent projects with 150+ active
  tracks, the dispatch cycle writes these files simultaneously every minute,
  flooding the kernel inotify event queue (default 16 384 events) and causing
  IN_Q_OVERFLOW.  Note: the exclusion runs in Python after watchdog has already
  read the event from the kernel queue, so the kernel queue still fills even
  with exclusions configured.  Filtering is cheap and may prevent some
  overflow scenarios, but is not a complete fix on its own.

  Overflow recovery (v0.35.0):
  When the kernel inotify queue overflows, events are silently dropped and the
  index falls out of sync.  ``_on_overflow()`` handles the recovery path:
  it schedules a coalesced ``surface()`` rescan after a configurable backoff
  (default 10 s) so missed events are caught up once the flood quiets.
  Multiple overflow signals during the backoff window are debounced into one
  rescan.  ``_schedule_rescan()``'s ``_rescan_pending`` flag prevents stacking
  rescans if the timer fires again before the writer thread drains the queue.

  Overflow signals arrive via watchdog's ``on_error`` callback (called on
  emitter errors including IN_Q_OVERFLOW on some watchdog versions) and can
  also be triggered directly by callers (e.g. the health-monitor probe).
  Overflow counts and rescan completions are logged to stderr so daemon-level
  log scrapers can observe them.

  Cascade prevention (v0.36.0):
  watchdog ≥7.0 handles IN_Q_OVERFLOW by calling ``on_queue_overflow()`` on
  every ``InotifyWatchGroup`` registered with the shared inotify fd.  Each
  call invokes ``_add_all_callbacks(path)`` which re-registers inotify watches
  on every subdirectory below that path.  With 25+ watched paths on a large
  project, the re-registration generates many inotify events that immediately
  overflow the queue again, creating an infinite cascade: overflow →
  re-register → overflow → re-register.  Normal events never drain.

  The fix: at module load time, replace ``InotifyWatchGroup.on_queue_overflow``
  with a no-op.  Recovery is still handled by ``_on_overflow()`` triggered via
  ``_Handler.on_events_lost()`` (also new in v0.36.0), which watchdog 7.x
  calls after each overflow.  The monkeypatch is guarded with
  ``try/except (ImportError, AttributeError)`` and silently skips on watchdog
  versions that do not have this class (< 7.0, non-Linux).
"""
from __future__ import annotations

import collections
import itertools
import os
import queue
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from scry.service.write_retry import WriteRetry
from scry.service._inotify_observer import AVAILABLE as _INOTIFY_AVAILABLE
from scry.service._inotify_observer import SingleFdInotifyObserver

# ---------------------------------------------------------------------------
# Cascade-prevention monkeypatch (v0.36.0) — watchdog ≥7.0 only.
# Only needed when using watchdog's Observer (non-Linux fallback).
#
# watchdog ≥7.0 calls InotifyWatchGroup.on_queue_overflow() for EVERY watched
# path when the kernel inotify queue overflows.  Each call runs
# _add_all_callbacks() to re-register watches on all subdirectories.  With 25+
# watched paths the re-registration generates thousands of inotify events that
# immediately refill the queue, creating a perpetual overflow→reconcile loop
# that starves the event-delivery thread and prevents the write queue from
# receiving any new events.
#
# Replacing on_queue_overflow() with a no-op stops the cascade.  Recovery is
# handled by _Handler.on_events_lost() (called by watchdog 7.x after each
# overflow) which routes to ScryWatcher._on_overflow() for a coalesced rescan.
#
# Guard: ImportError or AttributeError means this watchdog version does not
# have InotifyWatchGroup (< 7.0, Windows, macOS) — leave unchanged.
# ---------------------------------------------------------------------------
_WATCHDOG_OVERFLOW_PATCHED: bool = False
try:
    from watchdog.observers.inotify import (  # type: ignore[import]
        InotifyWatchGroup as _InotifyWatchGroup,
    )

    def _scry_noop_on_queue_overflow(self: Any) -> None:  # type: ignore[misc]
        """No-op replacement for InotifyWatchGroup.on_queue_overflow().

        Prevents the reconcile cascade on overflow.  Recovery is handled
        by scry's _Handler.on_events_lost() / ScryWatcher._on_overflow().
        """

    _InotifyWatchGroup.on_queue_overflow = _scry_noop_on_queue_overflow  # type: ignore[method-assign]
    _WATCHDOG_OVERFLOW_PATCHED = True
except (ImportError, AttributeError):
    pass  # watchdog version without InotifyWatchGroup — no patch needed

from scry.config import (
    DEBOUNCE_MS,
    EXCLUDED_DIRS,
    get_db,
    get_db_path,
    get_db_readonly,
    get_scan_exclude_subdir_names,
    get_scan_project_dirs,
    get_index_heartbeat_path,
    get_lock_path,
    get_periodic_rescan_s,
    get_project_root,
    get_watch_exclude_dirs,
    is_scry_own_db_file,
    scry_data_dir_real,
    get_watch_exclude_filenames,
    get_watch_exclude_subdir_names,
    get_watch_respect_ignore_dirs,
    get_watch_track_tree_dirs,
)
from scry.service.body_guard import is_ignored
from scry.service.surface import handle_file_deletion, handle_subtree_deletion, reindex_file


def _make_inotify_observer() -> "Observer | SingleFdInotifyObserver":
    """Return the best available observer for this platform.

    On Linux: ``SingleFdInotifyObserver`` — single fd, single reader thread.
    One thread replaces the ~530 watchdog InotifyEmitter threads that each
    ``Observer.schedule()`` call created, eliminating the CPU overhead from
    thread context-switching.

    Non-Linux (macOS, Windows): fall back to watchdog's ``Observer``.
    """
    if _INOTIFY_AVAILABLE:
        return SingleFdInotifyObserver()
    return Observer()


# Diagnostic threshold: log a warning when the pending-event queue exceeds
# this many items.  Used for monitoring only; does NOT trigger a rescan.
# (Earlier versions used this to schedule a full surface() rescan, which
# caused a perpetual-stall: the 15-min rescan blocked the writer thread,
# new events re-triggered the overflow on completion, and the cycle repeated.
# See v0.33.0 release notes.)
OVERFLOW_QUEUE_THRESHOLD: int = 256

# Default backoff (seconds) between detecting an inotify kernel-queue overflow
# and scheduling the recovery rescan.  Multiple overflow signals within this
# window are debounced into one rescan.  Configurable via ScryWatcher
# constructor for tests (use a short value like 0.5 to keep tests fast).
_OVERFLOW_BACKOFF_S: float = 10.0

# Minimum seconds between consecutive full rescans (v0.48.0).
# After a rescan completes, the next rescan cannot start until this interval
# has elapsed.  Prevents perpetual back-to-back rescans from starving modify
# events when overflows recur during a rescan window.
_RESCAN_COOLDOWN_S: float = 30.0
# Share of one core the periodic sweep's walk may use.  The health check fails
# a daemon over 25 % in a sample of a few seconds.
_SWEEP_CPU_DUTY: float = 0.20
# Idle time required between two sweeps.  Shorter than the rescan cooldown: a
# paced sweep runs for tens of seconds and must not make the next one skip.
_SWEEP_GAP_S: float = 15.0

# An event slower than this is logged, so a late file can be explained.
_SLOW_EVENT_S = 2.0
# So is a run of queued work this long, with the number of events of each kind.
_SLOW_RUN_S = 8.0


class LockFile:
    """PID-based primary election. Single in-process, multi-session safe."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def claim(self) -> bool:
        my_pid = os.getpid()
        if self.path.exists():
            try:
                holder = int(self.path.read_text().strip() or "0")
            except (OSError, ValueError):
                holder = 0
            if holder and holder != my_pid and _pid_alive(holder):
                return False
        self.path.write_text(str(my_pid))
        return True

    def release(self) -> None:
        try:
            if self.path.exists() and int(self.path.read_text().strip() or "0") == os.getpid():
                self.path.unlink()
        except (OSError, ValueError):
            pass


def _pid_alive(pid: int) -> bool:
    """Return True if *pid* is a currently-running process.

    On POSIX: uses ``os.kill(pid, 0)`` (signal 0 probes liveness without
    sending a real signal).

    On Windows: ``os.kill(pid, 0)`` raises ``SystemError`` (WinError 87)
    on some Python versions.  Use OpenProcess / GetExitCodeProcess via
    ctypes instead.  STILL_ACTIVE = 259 means the process is running.
    (Fix based on upstream PR #1 by fiskema-cpu, 2026-06-16.)
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_INFORMATION = 0x0400
            handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
                PROCESS_QUERY_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ctypes.windll.kernel32.GetExitCodeProcess(  # type: ignore[attr-defined]
                    handle, ctypes.byref(exit_code)
                )
                return exit_code.value == 259  # STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    # On Linux, treat zombie processes as dead: os.kill(pid, 0) succeeds for
    # zombies (they remain in the process table until reaped), but they cannot
    # hold a lock in any meaningful sense — the Python process has exited.
    if sys.platform == "linux":
        try:
            status = Path(f"/proc/{pid}/status").read_text()
            for line in status.splitlines():
                if line.startswith("State:"):
                    # "State:\tZ (zombie)" — treat Z as dead
                    if "\tZ" in line or " Z " in line:
                        return False
                    break
        except OSError:
            pass
    return True


class _Debouncer:
    """Per-path delayed callback. Resets the timer when the same path fires again."""

    def __init__(self, delay_ms: int, callback) -> None:
        self.delay = delay_ms / 1000.0
        self.callback = callback
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def trigger(self, key: str, *args) -> None:
        with self._lock:
            existing = self._timers.get(key)
            if existing is not None:
                existing.cancel()
            timer = threading.Timer(self.delay, self._fire, args=(key, args))
            self._timers[key] = timer
            timer.daemon = True
            timer.start()

    def _fire(self, key: str, args: tuple) -> None:
        with self._lock:
            self._timers.pop(key, None)
        try:
            self.callback(*args)
        except Exception as exc:
            # Watcher must never crash; log and swallow per-event errors.
            print(f"[scry watcher] error processing {key!r}: {exc}", file=sys.stderr)

    def shutdown(self) -> None:
        with self._lock:
            for t in self._timers.values():
                t.cancel()
            self._timers.clear()


class _Handler(FileSystemEventHandler):
    def __init__(self, watcher: "ScryWatcher") -> None:
        self.watcher = watcher

    def skip_dir(self, path: str) -> bool:
        """True if the folder at *path* gets no inotify watch."""
        w = self.watcher
        name = os.path.basename(path)
        if name.startswith(".") or name in EXCLUDED_DIRS:
            return True
        if name in w._exclude_subdir_names or name in w._scan_names:
            return True
        try:
            rel = Path(path).relative_to(w.project_root).as_posix()
        except ValueError:
            return False
        if any(rel == d or rel.startswith(d + "/") for d in w._exclude_dirs):
            return True
        inside_linked = w._linked_child(rel) is not None
        if os.path.islink(path):
            # A linked project is watched by _schedule_for_symlink, through
            # its link path.  Links inside one are not followed (the sweep
            # does not follow them), and a link back into this project would
            # give a folder that is already watched a second name.
            if inside_linked or w._is_project_link(rel) or w._points_inside(path):
                return True
        return w._ignored_event(rel, is_dir=True)

    def _excluded(self, path: str) -> bool:
        try:
            rel = Path(path).relative_to(self.watcher.project_root)
        except ValueError:
            return True  # outside project root — exclude
        # Exclude by directory component name or leading-dot prefix.
        if any(p in EXCLUDED_DIRS or p.startswith(".") for p in rel.parts):
            return True
        # Folders the scan prunes, and a linked project's ignored files.
        if self.watcher._scan_names and any(
            p in self.watcher._scan_names for p in rel.parts[:-1]
        ):
            return True
        if self.watcher._ignored_event(rel.as_posix()):
            return True
        # Never react to the index's own DB or sidecars, whatever the path to
        # them looks like (a symlinked .scry has no dot part in its real path).
        if is_scry_own_db_file(path, self.watcher._own_data_dir):
            return True
        # Exclude by filename — high-frequency operational files configured
        # via [watch] exclude_filenames in config.toml.  These never carry
        # @scry.entry markers so skipping them has no recall cost and
        # prevents inotify IN_Q_OVERFLOW floods on busy multi-agent projects.
        if self.watcher._exclude_filenames and rel.name in self.watcher._exclude_filenames:
            return True
        # Exclude by directory path prefix — directories configured via
        # [watch] exclude_dirs in config.toml.  Belt-and-suspenders: these
        # directories are also excluded from inotify registration in
        # _schedule_watches(), but events from symlink-watched subtrees can
        # still reach this handler, so we filter here too.
        if self.watcher._exclude_dirs:
            rel_str = str(rel)
            if any(
                rel_str == d or rel_str.startswith(d + "/")
                for d in self.watcher._exclude_dirs
            ):
                return True
        # Exclude by directory name component — directories listed in
        # _exclude_subdir_names are excluded anywhere in the tree.  Belt-and-
        # suspenders alongside _walk_and_schedule which prevents kernel-level
        # watch registration, but events from symlink-watched subtrees can
        # still arrive so we filter here too.
        if self.watcher._exclude_subdir_names and any(
            p in self.watcher._exclude_subdir_names for p in rel.parts
        ):
            return True
        # Track-tree dirs (v0.49.0): excluded from the main watch walk but
        # targeted per-track watches are registered for specific subdirs.
        # Allow paths that match the per-track watch pattern; exclude all others
        # (including .instances/, state files, timestamps, locks, etc.).
        if self.watcher._track_tree_dirs:
            rel_str = str(rel)
            for td in self.watcher._track_tree_dirs:
                if rel_str == td or rel_str.startswith(td + "/"):
                    if rel_str == td:
                        return True  # the tree root dir itself — not a file
                    suffix = rel_str[len(td) + 1:]  # e.g. "scry-worker/reports/foo.md"
                    parts = Path(suffix).parts
                    if not parts:
                        return True
                    # Dot-dirs and EXCLUDED_DIRS at any path level are always excluded.
                    if any(p in EXCLUDED_DIRS or p.startswith(".") for p in parts):
                        return True
                    # Allow files directly in the track tree root (e.g. AUDITOR_ROADMAP.md).
                    if len(parts) == 1:
                        return False
                    # Allow files directly in a track dir (wake.md, canary.md, etc.).
                    if len(parts) == 2:
                        return False
                    # Allow files anywhere under track/reports/ (recursive watch).
                    if parts[1] == "reports":
                        return False
                    # Allow files directly in track/inbox/ (non-recursive watch).
                    if parts[1] == "inbox" and len(parts) == 3:
                        return False
                    # Exclude everything else (.instances already caught by dot
                    # check; also excludes state/, followup/, .consumed/, etc.).
                    return True
        return False

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory or self._excluded(event.src_path):
            return
        self.watcher.debounce_modify(event.src_path)

    def on_created(self, event: FileSystemEvent) -> None:
        if self._excluded(event.src_path):
            return
        if event.is_directory:
            created = Path(event.src_path)
            # Check if this is a new track directory under a track tree (v0.49.0).
            # When a new track dir appears directly under a watch_track_tree_dirs
            # path, register its targeted watches immediately so wake reports,
            # wake.md, and inbox messages are live-indexed from first write.
            if self.watcher._track_tree_dirs:
                for td_rel in self.watcher._track_tree_dirs:
                    td_abs = self.watcher.project_root / td_rel
                    try:
                        rel = created.relative_to(td_abs)
                    except ValueError:
                        continue
                    if len(rel.parts) == 1 and not rel.parts[0].startswith("."):
                        self.watcher._add_track_watches(created)
                        return
            # New directory created — check if it's a symlink to a directory
            # (watchdog fires on_created with is_directory=True for dir symlinks on Linux)
            self.watcher._schedule_for_symlink(event.src_path)
            return
        # Check if a newly created file is actually a directory symlink
        # (some platforms report symlinks as files)
        p = Path(event.src_path)
        if p.is_symlink() and p.is_dir():
            self.watcher._schedule_for_symlink(event.src_path)
            return
        self.watcher.debounce_modify(event.src_path)

    def on_deleted(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            # May be a tracked symlink directory being removed
            self.watcher._unschedule_for_symlink(event.src_path)
            return
        # Check if the deleted path was a tracked symlink watch
        if event.src_path in self.watcher._symlink_watches:
            self.watcher._unschedule_for_symlink(event.src_path)
            return
        self.watcher.debounce_delete(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        # Apply _excluded check on both paths — same gate as on_modified /
        # on_created.  Without it, symlink-target paths (e.g. real paths under
        # a watched symlink like agent/projects/scry → /mnt/ext/scry) bypass
        # exclusion and flood the writer with "not in subpath" errors, because
        # reindex_file() calls abs_path.relative_to(project_root) which raises
        # ValueError for paths outside project_root.
        if hasattr(event, "src_path") and event.src_path and not self._excluded(event.src_path):
            self.watcher.debounce_delete(event.src_path)
        if hasattr(event, "dest_path") and event.dest_path and not self._excluded(event.dest_path):
            self.watcher.debounce_modify(event.dest_path)

    def on_error(self, event) -> None:  # type: ignore[override]
        """Called by watchdog on emitter errors (including inotify overflow).

        Triggers the overflow-recovery path: a coalesced rescan is scheduled
        after a backoff period to catch up on events the kernel dropped.
        Multiple calls are debounced — only one rescan is queued.
        """
        self.watcher._on_overflow()

    def on_events_lost(self, event) -> None:  # type: ignore[override]
        """Called by watchdog ≥7.0 after the inotify queue overflows.

        watchdog 7.x dispatches an EventsLostEvent after all on_queue_overflow()
        callbacks finish, then calls on_events_lost() on registered handlers.
        With the cascade-prevention monkeypatch active, on_queue_overflow() is
        a no-op, so the EventsLostEvent is the first (and only) signal that
        overflow occurred.  Trigger the same recovery path as on_error().
        """
        self.watcher._on_overflow()


class ScryWatcher:
    def __init__(
        self,
        project_root: Optional[Path] = None,
        db_path: Optional[Path] = None,
        debounce_ms: int = DEBOUNCE_MS,
        exclude_filenames: Optional[frozenset] = None,
        exclude_dirs: Optional[frozenset] = None,
        exclude_subdir_names: Optional[frozenset] = None,
        overflow_backoff_s: float = _OVERFLOW_BACKOFF_S,
        periodic_rescan_s: Optional[int] = None,
        track_tree_dirs: Optional[frozenset] = None,
    ) -> None:
        self.project_root = project_root or get_project_root()
        self.db_path = db_path or get_db_path()
        # Filenames to silently ignore in file-system events.  Loaded from
        # config.toml [watch] exclude_filenames.  Prevents high-frequency
        # operational files (dispatch-skip-count.txt, gate-log.jsonl, …)
        # from flooding the kernel inotify queue and triggering IN_Q_OVERFLOW
        # on projects with many active tracks.  None → load from config.
        if exclude_filenames is None:
            self._exclude_filenames: frozenset = get_watch_exclude_filenames(self.project_root)
        else:
            self._exclude_filenames = frozenset(exclude_filenames)
        # Directory paths (relative to project root, no trailing slash) to
        # completely exclude from inotify watching.  Unlike exclude_filenames,
        # these directories are never registered with the kernel at all, so no
        # events for them reach the inotify queue.  This prevents IN_Q_OVERFLOW
        # on large projects with high-churn operational directories (e.g.
        # agent/runtime/tracks) that never carry @scry.entry markers.  The cold
        # scan still picks up changes via mtime comparison on every rescan, so
        # markers in excluded directories are indexed with higher latency but
        # never permanently missed.  None → load from config.
        self._own_data_dir: str = scry_data_dir_real(self.project_root)
        if exclude_dirs is None:
            self._exclude_dirs: frozenset = get_watch_exclude_dirs(self.project_root)
        else:
            self._exclude_dirs = frozenset(exclude_dirs)
        # Directory bare names (e.g. ".instances") to exclude from inotify
        # watching anywhere in the project tree.  When non-empty,
        # _schedule_watches() uses a manual recursive walk instead of a single
        # recursive=True call, skipping directories whose basename is in this
        # set (and all dot-directories, which are always excluded).  This
        # prevents IN_Q_OVERFLOW from high-churn subdirectories that exist
        # under many parent paths without needing to enumerate each parent in
        # exclude_dirs.  None → load from config [watch] exclude_subdir_names.
        if exclude_subdir_names is None:
            self._exclude_subdir_names: frozenset = get_watch_exclude_subdir_names(
                self.project_root
            )
        else:
            self._exclude_subdir_names = frozenset(exclude_subdir_names)
        # Folders the scan already prunes (scan_exclude_subdir_names, opt-in)
        # get no watch either.  scan_project_dirs (opt-in) marks folders whose
        # children are linked projects: each is watched through its link path
        # and follows its own ignore files, as the scan does.
        self._scan_names: frozenset = get_scan_exclude_subdir_names(self.project_root)
        self._project_dirs: frozenset = get_scan_project_dirs(self.project_root)
        self._ignore_dirs: frozenset = get_watch_respect_ignore_dirs(self.project_root)
        # Track-tree dirs (v0.49.0): paths that use per-track selective watches.
        # For each listed dir, _setup_track_tree_watches() registers targeted
        # watches on track roots, reports/, and inbox/ — never .instances/ or
        # other high-churn state.  Treated like _exclude_dirs in _schedule_watches()
        # (skipped by the depth walk) but then handled selectively.
        # None → load from config [watch] watch_track_tree_dirs.
        if track_tree_dirs is None:
            self._track_tree_dirs: frozenset = get_watch_track_tree_dirs(self.project_root)
        else:
            self._track_tree_dirs = frozenset(track_tree_dirs)
        # Set of track dir abs-path strings already registered (dedup guard for
        # _add_track_watches() called from multiple paths).
        self._track_watches: set[str] = set()
        self._track_watches_lock = threading.Lock()
        # Rescan cooldown timestamp (v0.48.0).  Monotonic time of the last
        # completed rescan.  Initialised to (now - cooldown) so the first
        # rescan is schedulable immediately.
        self._last_rescan_time: float = time.monotonic() - _RESCAN_COOLDOWN_S
        self.lock = LockFile(get_lock_path(self.project_root))
        self.is_primary = False
        self._observer: Optional[Observer] = None
        self._debouncer = _Debouncer(debounce_ms, self._enqueue_modify)
        self._delete_debouncer = _Debouncer(debounce_ms, self._enqueue_delete)
        # Events whose write failed on a locked database go back on the queue.
        self._retry = WriteRetry(
            lambda kind, path: self._write_queue.put(
                (1, next(self._write_seq), (kind, path))
            )
        )
        self._stopped = False
        # DR11: symlink watches — maps symlink_abs_path -> (resolved_target_str, watchdog.Watch)
        # Uses self._observer.schedule() instead of separate Observer instances so all
        # watched paths share one inotify fd.  Creating one Observer per symlinked project
        # (the old approach) caused inotify watch exhaustion on repos with 20+ linked projects,
        # silently killing all file-change delivery.
        self._symlink_watches: dict[str, tuple[str, Any]] = {}
        # Background cold-scan thread (set by start(); join in tests to await completion)
        self.cold_scan_thread: Optional[threading.Thread] = None
        # Serial write queue (v0.30.0 — priority-based since v0.40.0).
        # Items are 3-tuples: (priority, seq, (kind, path_str)).
        # priority 0 = rescan + sentinel (high priority); priority 1 = modify/delete;
        # priority 2 = the periodic sweep's writes, so file events go first.
        # seq is a monotonic counter that breaks ties within the same priority (FIFO).
        # Sentinel: (0, seq, None) → writer thread exits.
        # Rescan has priority 0 so it jumps ahead of modify events, ensuring the
        # overflow-recovery rescan runs within seconds even with a large pending queue.
        self._write_queue: queue.PriorityQueue = queue.PriorityQueue()
        self._write_seq = itertools.count()
        self._writer_thread: Optional[threading.Thread] = None
        # Guards against scheduling more than one pending rescan at a time.
        self._rescan_pending = False
        self._rescan_lock = threading.Lock()
        # The periodic sweep walks on its own thread and hands its writes to
        # the writer at the lowest priority.  Guarded by _rescan_lock.
        # One thread for every sweep: glibc gives a new thread its own heap
        # arena, and each keeps the size of the sweep it served (a new thread
        # per sweep grew the daemon by 13 MB a minute on an 86k-file project).
        self._sweep_pool: Optional[ThreadPoolExecutor] = None
        self._sweep_future: Optional[Future] = None
        self._sweep_running = False
        self._last_sweep_time: float = time.monotonic() - _RESCAN_COOLDOWN_S
        self._sweep_stop = threading.Event()  # ends a paced walk's rest
        # Path to the index-activity heartbeat file (set in start()).
        self._index_hb_path: Optional[Path] = None
        # Overflow recovery (v0.35.0).
        # _overflow_count: cumulative total of overflow signals received.
        # _overflow_backoff_s: seconds to wait after last overflow before rescanning.
        # _overflow_timer: pending backoff timer (None when no overflow in flight).
        # _overflow_timer_lock: guards _overflow_timer.
        self._overflow_backoff_s: float = overflow_backoff_s
        self._overflow_count: int = 0
        self._overflow_timer: Optional[threading.Timer] = None
        self._overflow_timer_lock = threading.Lock()
        # Periodic rescan interval (v0.47.1): when > 0, a background timer
        # fires surface(force=False) every N seconds so excluded directories
        # (which have no inotify watches) stay indexed with bounded latency.
        # None → load from config [watch] periodic_rescan_s.
        self._periodic_rescan_s: int = (
            get_periodic_rescan_s(self.project_root)
            if periodic_rescan_s is None
            else max(0, int(periodic_rescan_s))
        )
        self._periodic_rescan_timer: Optional[threading.Timer] = None

    def _is_project_link(self, rel: str) -> bool:
        """True if *rel* is a direct child of a scan_project_dirs entry."""
        return rel.rpartition("/")[0] in self._project_dirs

    def _linked_child(self, rel: str) -> Optional[str]:
        """The scan_project_dirs child that *rel* lies inside, else None."""
        for pd in self._project_dirs:
            if rel.startswith(pd + "/"):
                name, sep, _rest = rel[len(pd) + 1 :].partition("/")
                if sep:
                    return f"{pd}/{name}"
        return None

    def _ignored_event(self, rel: str, is_dir: bool = False) -> bool:
        """True if the ignore files rule *rel* out of live indexing.

        Inside a linked project, and under a respect_ignore_files_in folder.
        """
        if self._linked_child(rel) is None and not any(
            rel.startswith(d + "/") for d in self._ignore_dirs
        ):
            return False
        return is_ignored(
            rel + "/" if is_dir else rel, self.project_root, self._project_dirs
        )

    def _points_inside(self, link: str) -> bool:
        """True if the symlink resolves to a folder inside the project."""
        try:
            return Path(link).resolve().is_relative_to(self.project_root.resolve())
        except OSError:
            return False

    def _schedule_watches(self, handler: "_Handler") -> None:
        """Register inotify watches on the project tree.

        When ``_exclude_dirs`` is empty, watches the entire project root
        recursively (original behaviour).  When ``_exclude_dirs`` is non-empty,
        builds a selective watch list by walking the first two directory levels
        of the project root and skipping any subtree whose relative path starts
        with an excluded prefix.  Excluded directories are never registered with
        the kernel, so their events never enter the inotify queue — this is the
        only mechanism that reliably prevents IN_Q_OVERFLOW for high-churn
        subdirectories on large projects.

        The root is always scheduled non-recursively so top-level file changes
        (e.g. wake.md, concept.md) are still observed.  For every non-excluded
        top-level subdirectory a recursive watch is added.  Excluded top-level
        directories are skipped entirely.  For top-level directories whose NAME
        is a prefix of an excluded path (e.g. ``agent/`` when excluding
        ``agent/runtime/tracks``), the directory itself is watched
        non-recursively and its immediate children that are not excluded get
        recursive watches — this preserves live watching for siblings like
        ``agent/design/``.

        Note: ``_exclude_subdir_names`` (v0.48.0) only affects Python-level
        event filtering in ``_Handler._excluded()``.  Kernel watch registration
        always uses the depth-limited ``_exclude_dirs`` mechanism here.
        """
        if self._observer is None:
            return
        if not self._exclude_dirs and not self._track_tree_dirs:
            # Simple case: watch everything recursively.
            self._observer.schedule(handler, str(self.project_root), recursive=True)
            return

        # Normalise to a list for iteration.  _track_tree_dirs paths are treated
        # exactly like _exclude_dirs in this walk: the main observer never
        # registers recursive watches for them.  Per-track targeted watches are
        # added by _setup_track_tree_watches() after this method returns.
        exc_dirs = list(self._exclude_dirs | self._track_tree_dirs)

        def _path_is_excluded(rel: str) -> bool:
            """True if rel is a prefix of any excluded dir or matches exactly."""
            return any(rel == e or rel.startswith(e + "/") for e in exc_dirs)

        def _path_is_ancestor_of_excluded(rel: str) -> bool:
            """True if rel is a strict ancestor of any excluded dir."""
            return any(e.startswith(rel + "/") for e in exc_dirs)

        def _pruned(d: Path) -> bool:
            """A file, or a dependency folder.  exclude_dirs matches are
            left to the caller, which logs them."""
            if not d.is_dir():
                return True
            rel = d.relative_to(self.project_root).as_posix()
            return handler.skip_dir(str(d)) and not _path_is_excluded(rel)

        # Watch project root non-recursively (top-level files like wake.md).
        try:
            self._observer.schedule(handler, str(self.project_root), recursive=False)
        except OSError as exc:
            print(
                f"[scry watcher] WARNING: could not watch root {self.project_root}: {exc}",
                file=sys.stderr,
            )

        # Walk depth-1 and depth-2 of the project root to build selective
        # watches.  Depth-2 is needed to handle cases like
        # exclude_dirs=["agent/runtime/tracks"] where we still want recursive
        # watches on agent/design/, agent/lessons/, etc.
        for d1 in sorted(self.project_root.iterdir()):
            if _pruned(d1):
                continue
            rel1 = d1.name  # depth-1 relative path
            if _path_is_excluded(rel1):
                # Entirely excluded — skip.
                print(
                    f"[scry watcher] inotify exclusion: skipping {rel1!r} "
                    "(matched exclude_dirs)",
                    file=sys.stderr,
                )
                continue
            if not _path_is_ancestor_of_excluded(rel1):
                # No excluded child — watch this subtree recursively.
                try:
                    self._observer.schedule(handler, str(d1), recursive=True)
                except OSError as exc:
                    print(
                        f"[scry watcher] WARNING: could not watch {rel1!r}: {exc}",
                        file=sys.stderr,
                    )
                continue
            # This dir has an excluded descendant — watch it non-recursively
            # and descend manually to depth 2.
            try:
                self._observer.schedule(handler, str(d1), recursive=False)
            except OSError as exc:
                print(
                    f"[scry watcher] WARNING: could not watch {rel1!r}: {exc}",
                    file=sys.stderr,
                )
            for d2 in sorted(d1.iterdir()):
                if _pruned(d2):
                    continue
                rel2 = f"{rel1}/{d2.name}"  # depth-2 relative path
                if _path_is_excluded(rel2):
                    print(
                        f"[scry watcher] inotify exclusion: skipping {rel2!r} "
                        "(matched exclude_dirs)",
                        file=sys.stderr,
                    )
                    continue
                if not _path_is_ancestor_of_excluded(rel2):
                    # No excluded child at depth 3+ — watch recursively.
                    try:
                        self._observer.schedule(handler, str(d2), recursive=True)
                    except OSError as exc:
                        print(
                            f"[scry watcher] WARNING: could not watch {rel2!r}: {exc}",
                            file=sys.stderr,
                        )
                    continue
                # This dir has an excluded descendant at depth 3 — watch it
                # non-recursively and add recursive watches on non-excluded
                # depth-3 children.  (Depth-3 exclusions are uncommon; if
                # needed in future, generalise this into a recursive helper.)
                try:
                    self._observer.schedule(handler, str(d2), recursive=False)
                except OSError as exc:
                    print(
                        f"[scry watcher] WARNING: could not watch {rel2!r}: {exc}",
                        file=sys.stderr,
                    )
                for d3 in sorted(d2.iterdir()):
                    if _pruned(d3):
                        continue
                    rel3 = f"{rel2}/{d3.name}"
                    if _path_is_excluded(rel3):
                        print(
                            f"[scry watcher] inotify exclusion: skipping {rel3!r} "
                            "(matched exclude_dirs)",
                            file=sys.stderr,
                        )
                        continue
                    try:
                        self._observer.schedule(handler, str(d3), recursive=True)
                    except OSError as exc:
                        print(
                            f"[scry watcher] WARNING: could not watch {rel3!r}: {exc}",
                            file=sys.stderr,
                        )

    def start(self, run_cold_scan: bool = True) -> None:
        self.is_primary = self.lock.claim()
        if not self.is_primary:
            return
        # Resolve index heartbeat path once so _write_index_heartbeat() is fast.
        self._index_hb_path = get_index_heartbeat_path(self.project_root)
        # Start the serial writer thread before the observer so events are
        # never enqueued into an un-drained queue.
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            daemon=True,
            name="scry-writer",
        )
        self._writer_thread.start()

        self._observer = _make_inotify_observer()
        self._observer.daemon = True
        # Wire overflow callback so IN_Q_OVERFLOW events trigger recovery rescan.
        # SingleFdInotifyObserver exposes this directly; watchdog.Observer does not
        # (overflow arrives via _Handler.on_error / on_events_lost instead).
        if isinstance(self._observer, SingleFdInotifyObserver):
            self._observer.overflow_callback = self._on_overflow
        # Start the reader thread BEFORE registering watches so the kernel-queue
        # is drained as events arrive.  With SingleFdInotifyObserver, the inotify
        # fd is opened in __init__ and watches are added immediately by schedule().
        # If the reader thread starts AFTER watches are registered, any events that
        # arrive during the registration window (e.g. from an ongoing dispatch
        # cycle) accumulate in the kernel queue.  On a 150-track project with
        # ~4800 events/s peak, the 16384-event kernel queue can overflow in <4 s —
        # well within the time it takes to register 941 watches.  An IN_Q_OVERFLOW
        # event sitting in the queue triggers a spurious full-project rescan (~10 min
        # at 90% CPU) the moment the reader thread starts.  Starting the reader
        # thread first prevents the overflow entirely.
        try:
            self._observer.start()
        except OSError as exc:
            print(
                f"[scry watcher] WARNING: could not start main observer: {exc}. "
                "Live file watching is disabled.",
                file=sys.stderr,
            )
            self._observer = None
        self._schedule_watches(_Handler(self))
        # DR11: schedule observers for any existing symlinks under agent/projects/
        self._setup_existing_symlink_observers()
        # v0.49.0: targeted per-track watches for watch_track_tree_dirs paths.
        for _td_rel in self._track_tree_dirs:
            _td_abs = self.project_root / _td_rel
            if _td_abs.is_dir():
                self._setup_track_tree_watches(_td_abs)
        if run_cold_scan:
            # Run cold scan in a background thread so the MCP server can start
            # accepting connections immediately. Large projects (many symlinked
            # sub-projects + scry__file body indexing) can take 30+ seconds to
            # scan, which would otherwise exceed the MCP handshake timeout.
            t = threading.Thread(target=self.cold_scan, daemon=True, name="scry-cold-scan")
            t.start()
            self.cold_scan_thread = t
        # Arm periodic rescan timer (v0.47.1): catches changes in excluded
        # directories that have no inotify watches.
        self._start_periodic_rescan()

    def _setup_existing_symlink_observers(self) -> None:
        """DR11: At startup, schedule observers for any existing directory symlinks.

        Skipped when ``agent/projects`` (or any ancestor of it) is in
        ``_exclude_dirs``.  Adding recursive inotify watches on 20+ linked
        projects (each with node_modules/, .git/, etc.) exhausts
        ``fs.inotify.max_user_watches`` and pins CPU at 90-95% while the
        kernel registers tens of thousands of watches.  Excluding
        ``agent/projects`` from ``exclude_dirs`` prevents both the depth-2
        watch in ``_schedule_watches()`` and this symlink-observer setup.
        """
        for projects_rel in sorted({"agent/projects"} | set(self._project_dirs)):
            projects_dir = self.project_root / projects_rel
            if not projects_dir.is_dir():
                continue
            # Skip if the projects directory itself is in exclude_dirs.
            if any(
                projects_rel == e or projects_rel.startswith(e + "/")
                for e in self._exclude_dirs
            ):
                continue
            for entry in projects_dir.iterdir():
                if entry.is_symlink() and entry.is_dir():
                    self._schedule_for_symlink(str(entry))

    def _setup_track_tree_watches(self, tree_root: Path) -> None:
        """v0.49.0: Register targeted per-track watches for a track tree dir.

        Called for each path in ``_track_tree_dirs`` after the main
        ``_schedule_watches()`` call.  Registers:

        - One non-recursive watch on ``tree_root`` to detect new track dirs.
        - For each immediate non-hidden subdir: ``_add_track_watches()`` sets
          up per-track targeted watches.

        This eliminates inotify IN_Q_OVERFLOW from high-churn dirs like
        ``.instances/`` (never registered) while keeping live indexing for
        markers in reports/, wake.md, inbox/, and canary.md.
        """
        if self._observer is None:
            return
        # Non-recursive watch on the tree root so new track directories
        # trigger on_created() → _add_track_watches().
        try:
            self._observer.schedule(_Handler(self), str(tree_root), recursive=False)
        except OSError as exc:
            print(
                f"[scry watcher] WARNING: could not watch track tree {tree_root}: {exc}",
                file=sys.stderr,
            )
            return
        # Register targeted watches for all existing track directories.
        for entry in sorted(tree_root.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                self._add_track_watches(entry)

    def _add_track_watches(self, track_dir: Path) -> None:
        """v0.49.0: Register targeted watches for one track directory.

        Idempotent — a second call for the same track_dir is a no-op.

        Watches registered:
        1. ``track_dir/`` non-recursive — files directly in the track root:
           wake.md, canary.md, state changes.
        2. ``track_dir/reports/`` recursive — wake reports and other reports
           carrying @scry.entry markers.  Skipped if the dir does not exist
           yet (periodic rescan provides coverage until it is created).
        3. ``track_dir/inbox/`` non-recursive — incoming inbox messages.
           Skipped if absent.

        Intentionally NOT watched: .instances/ (high-churn state files that
        never carry markers), gate-log.jsonl, timestamps, lock files (covered
        by exclude_filenames filter at the handler level).
        """
        if self._observer is None:
            return
        track_key = str(track_dir)
        with self._track_watches_lock:
            if track_key in self._track_watches:
                return
            self._track_watches.add(track_key)
        # 1. Track root (non-recursive): wake.md, canary.md, state changes.
        try:
            self._observer.schedule(_Handler(self), str(track_dir), recursive=False)
        except OSError as exc:
            print(
                f"[scry watcher] WARNING: could not watch track {track_dir.name}: {exc}",
                file=sys.stderr,
            )
        # 2. Reports dir (recursive): wake reports with @scry.entry markers.
        reports_dir = track_dir / "reports"
        if reports_dir.is_dir():
            try:
                self._observer.schedule(_Handler(self), str(reports_dir), recursive=True)
            except OSError:
                pass
        # 3. Inbox dir (non-recursive): incoming messages.
        inbox_dir = track_dir / "inbox"
        if inbox_dir.is_dir():
            try:
                self._observer.schedule(_Handler(self), str(inbox_dir), recursive=False)
            except OSError:
                pass

    def _schedule_for_symlink(self, symlink_path: str) -> None:
        """DR11: Add a watch on a directory symlink's resolved target.

        Uses self._observer.schedule() so all watched paths share one inotify
        fd (the main observer's).  This fixes inotify watch exhaustion on repos
        with many linked projects: the old per-symlink Observer approach
        multiplied inotify instances and exhausted fs.inotify.max_user_watches
        silently, killing all file-change delivery.

        Guards against two failure modes:
        1. Circular self-reference (e.g. agent/projects/reflection → project root).
           The target would already be covered by the main observer.
        2. OSError (e.g. inotify watch limit reached on a large project tree).
           Log a warning and degrade gracefully — cold scan still indexes files.
        """
        if symlink_path in self._symlink_watches:
            return  # already watching
        if self._observer is None:
            # Main observer not started (inotify failed); can't add watches.
            return
        p = Path(symlink_path)
        if not p.is_symlink() or not p.is_dir():
            return
        try:
            real_target_path = Path(symlink_path).resolve()
        except OSError:
            return

        # Skip if the target IS the project root or an ancestor of it — already
        # watched by the main observer, and the recursive inotify walk would loop.
        try:
            if real_target_path == self.project_root or self.project_root.is_relative_to(real_target_path):
                return
        except (ValueError, OSError):
            pass

        watch_path = str(real_target_path)
        try:
            rel = p.relative_to(self.project_root).as_posix()
        except ValueError:
            rel = ""
        if self._linked_child(rel) is not None:
            return  # a link inside a linked project; the sweep skips it too
        if self._is_project_link(rel) and isinstance(
            self._observer, SingleFdInotifyObserver
        ):
            # A linked project listed by scan_project_dirs: watch it through
            # the link, so events carry the path the index uses.  (Watching
            # the target gives paths outside the project, which are dropped.)
            if self._points_inside(symlink_path) or any(
                rel == e or rel.startswith(e + "/") for e in self._exclude_dirs
            ):
                return
            watch_path = symlink_path

        try:
            watch = self._observer.schedule(
                _Handler(self), watch_path, recursive=True
            )
        except OSError as exc:
            # inotify watch limit or other OS resource exhaustion.
            print(
                f"[scry watcher] WARNING: could not schedule watch for {symlink_path!r}: {exc}. "
                "Live updates disabled for this symlink. "
                "To fix: echo fs.inotify.max_user_watches=524288 | sudo tee /etc/sysctl.d/99-inotify.conf && sudo sysctl -p",
                file=sys.stderr,
            )
            return
        self._symlink_watches[symlink_path] = (str(real_target_path), watch)

    def _unschedule_for_symlink(self, symlink_path: str) -> None:
        """DR11: Remove watch for a deleted symlink and flush its DB rows."""
        entry = self._symlink_watches.pop(symlink_path, None)
        if entry is None:
            return
        _resolved_target, watch = entry
        if self._observer is not None:
            try:
                self._observer.unschedule(watch)
            except Exception:
                pass
        # Compute the relative prefix this symlink had in the DB.
        # Route through the writer queue to stay on the single-writer path.
        try:
            rel_prefix = str(Path(symlink_path).relative_to(self.project_root)) + "/"
        except ValueError:
            return
        self._write_queue.put((1, next(self._write_seq), ("subtree_delete", rel_prefix)))

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._sweep_stop.set()
        # Cancel periodic rescan timer first (may re-arm if not stopped).
        if self._periodic_rescan_timer is not None:
            self._periodic_rescan_timer.cancel()
            self._periodic_rescan_timer = None
        # Cancel any pending overflow-recovery timer before stopping the
        # observer so the timer callback cannot fire on a stopped watcher.
        with self._overflow_timer_lock:
            if self._overflow_timer is not None:
                self._overflow_timer.cancel()
                self._overflow_timer = None
        # Unschedule all symlink watches BEFORE stopping the main observer so
        # that unschedule() can still reach the observer's internal watch map.
        for _key, (_target, watch) in list(self._symlink_watches.items()):
            if self._observer is not None:
                try:
                    self._observer.unschedule(watch)
                except Exception:
                    pass
        self._symlink_watches.clear()
        if self._observer is not None:
            self._observer.stop()
            try:
                self._observer.join(timeout=2)
            except RuntimeError:
                pass
            self._observer = None
        self._debouncer.shutdown()
        self._delete_debouncer.shutdown()
        self._retry.stop()
        if self._sweep_pool is not None:
            # A walk in progress sees _stopped and returns at once.
            self._sweep_pool.shutdown(wait=True, cancel_futures=True)
            self._sweep_pool = None
            self._sweep_future = None
        # Signal the writer thread to exit and wait for it.
        if self._writer_thread is not None:
            self._write_queue.put((0, next(self._write_seq), None))  # sentinel
            self._writer_thread.join(timeout=5)
            self._writer_thread = None
        if self.is_primary:
            self.lock.release()
            self.is_primary = False

    def debounce_modify(self, abs_path: str) -> None:
        if not self.is_primary:
            return
        self._debouncer.trigger(abs_path, abs_path)

    def debounce_delete(self, abs_path: str) -> None:
        if not self.is_primary:
            return
        self._delete_debouncer.trigger(abs_path, abs_path)

    # ------------------------------------------------------------------
    # Serial writer thread (v0.30.0)
    # ------------------------------------------------------------------

    def _enqueue_modify(self, abs_path: str) -> None:
        """Post-debounce: enqueue a modify event."""
        path = Path(abs_path)
        if path.exists() and path.is_file():
            self._write_queue.put((1, next(self._write_seq), ("modify", abs_path)))

    def _enqueue_delete(self, abs_path: str) -> None:
        """Post-debounce: enqueue a delete event.

        Like ``_enqueue_modify``, re-checks the disk: a delete followed at once
        by a recreate (rewrite tools, ``git checkout``) leaves the file present
        when the debounce fires, and flagging it missing would be wrong.  The
        recreate's own modify event re-indexes it.
        """
        if Path(abs_path).is_file():
            return
        self._write_queue.put((1, next(self._write_seq), ("delete", abs_path)))

    def _schedule_rescan(self, reason: str = "") -> None:
        """Schedule a full surface() rescan via the writer queue (idempotent).

        Respects a cooldown window (``_RESCAN_COOLDOWN_S``) after the previous
        rescan completed: if the cooldown has not elapsed, the request is
        silently dropped.  This prevents perpetual back-to-back rescans from
        starving modify events when overflows recur during a rescan window.
        A new overflow signal that arrives after the cooldown expires will
        successfully schedule the next rescan.
        """
        with self._rescan_lock:
            if self._rescan_pending:
                return
            # Cooldown: suppress if the last rescan finished too recently.
            if time.monotonic() - self._last_rescan_time < _RESCAN_COOLDOWN_S:
                return
            self._rescan_pending = True
        if reason:
            print(f"[scry watcher] scheduling full rescan: {reason}", file=sys.stderr)
        self._write_queue.put((0, next(self._write_seq), ("rescan", "")))

    def _on_overflow(self) -> None:
        """Handle kernel inotify queue overflow.

        Called when inotify signals that events were dropped (IN_Q_OVERFLOW),
        or when a caller wants to trigger recovery (e.g. the health-monitor
        detecting a stale index).  Schedules a coalesced ``surface()`` rescan
        after ``_overflow_backoff_s`` seconds so missed events are caught up.

        Design properties:
        - Rate-limited (leading edge): the FIRST overflow signal in a window
          schedules a rescan after backoff_s.  Subsequent signals within that
          window are suppressed (timer not reset), so the rescan fires on a
          predictable schedule even during sustained flooding.  Pure trailing-
          debounce (cancel-and-restart on every signal) would defer the rescan
          indefinitely when overflows arrive continuously.
        - Non-stacking: ``_schedule_rescan()``'s ``_rescan_pending`` flag
          prevents queuing a second rescan if the writer thread has not yet
          drained the first.
        - Non-blocking: returns immediately; the timer and rescan run on
          background threads.
        - Guard: does nothing when not primary (writer thread not running).
        """
        if not self.is_primary:
            return
        self._overflow_count += 1
        # Rate-limit (leading edge): schedule a rescan on the FIRST overflow
        # signal in this window.  If a timer is already running, suppress —
        # don't reset it.  The timer callback clears _overflow_timer so the
        # next flood can schedule a new one.
        with self._overflow_timer_lock:
            if self._overflow_timer is not None:
                # Already scheduled — suppress without resetting the deadline.
                # Still increment the counter (above) for log context.
                return
            t = threading.Timer(
                self._overflow_backoff_s,
                self._schedule_rescan_and_clear_overflow_timer,
                args=("inotify overflow recovery",),
            )
            t.daemon = True
            t.start()
            self._overflow_timer = t
        print(
            f"[scry watcher] inotify overflow #{self._overflow_count} detected — "
            f"scheduling rescan after {self._overflow_backoff_s:.0f}s backoff",
            file=sys.stderr,
        )

    def _schedule_rescan_and_clear_overflow_timer(self, reason: str = "") -> None:
        """Timer callback: clear the overflow timer then schedule the rescan.

        Clearing the timer first allows a new overflow signal arriving after
        this rescan starts to schedule the next rescan immediately (rather
        than being suppressed because the now-stale timer is still set).
        """
        with self._overflow_timer_lock:
            self._overflow_timer = None
        self._schedule_rescan(reason)

    def _start_periodic_rescan(self) -> None:
        """Arm the periodic-rescan timer (no-op when interval is 0 or not primary)."""
        if self._periodic_rescan_s <= 0 or not self.is_primary or self._stopped:
            return
        self._periodic_rescan_timer = threading.Timer(
            self._periodic_rescan_s,
            self._periodic_rescan_callback,
        )
        self._periodic_rescan_timer.daemon = True
        self._periodic_rescan_timer.start()

    def _periodic_rescan_callback(self) -> None:
        """Periodic timer fired: schedule a rescan and re-arm.

        Runs every ``_periodic_rescan_s`` seconds as long as the daemon is
        primary and not stopped.  The rescan is enqueued at priority 0 (same
        as overflow rescans) so it runs before any pending modify events.
        Primary use-case: catch changes in ``exclude_dirs`` directories that
        have no inotify watches (e.g. ``agent/runtime/tracks``).
        """
        if self._stopped:
            return
        if self._exclude_dirs or self._track_tree_dirs:
            # v0.52.4: stat-only sweep of the paths inotify does not cover
            # instead of a full surface() pass (see scry.service.sweep).
            self._schedule_sweep()
        else:
            self._schedule_rescan("periodic rescan (exclude_dirs coverage)")
        self._start_periodic_rescan()  # re-arm

    def _sweep_roots(self) -> set[str]:
        """Roots the periodic sweep walks, relative to the project root.

        The paths inotify does not watch (``exclude_dirs``, the track trees)
        plus every top-level directory that is watched.  The second group is
        the safety net for a file whose event was lost: a file created in a
        directory before its watch existed, or dropped from a full queue,
        is found by mtime within one interval instead of waiting for the
        next restart.  The sweep stats each file once, so walking the watched
        trees as well costs a fraction of a second on a 7k-file tree.
        """
        roots: set[str] = set(self._exclude_dirs | self._track_tree_dirs)
        try:
            for d in self.project_root.iterdir():
                if d.name.startswith(".") or not d.is_dir() or d.is_symlink():
                    continue
                roots.add(d.name)
        except OSError:
            pass
        return roots

    def _schedule_sweep(self) -> None:
        """Start a periodic stat-sweep unless one is running or just ran.

        The walk runs on its own thread with a read-only connection; only the
        writes go through the writer queue, behind any file event.  (Running
        the whole sweep on the writer held new files back for its duration.)
        """
        with self._rescan_lock:
            if self._sweep_running or self._rescan_pending or self._stopped:
                return
            now = time.monotonic()
            if (
                now - self._last_rescan_time < _RESCAN_COOLDOWN_S
                or now - self._last_sweep_time < _SWEEP_GAP_S
            ):
                return
            self._sweep_running = True
            if self._sweep_pool is None:
                self._sweep_pool = ThreadPoolExecutor(1, thread_name_prefix="scry-sweep")
            self._sweep_future = self._sweep_pool.submit(self._plan_sweep)

    def _plan_sweep(self) -> None:
        """Sweep thread: walk and compare, then queue the writes."""
        from scry.service.sweep import Pacer, SweepApply, plan_sweep

        started = time.monotonic()
        try:
            conn = get_db_readonly(self.db_path)
            try:
                plan = plan_sweep(
                    conn,
                    self.project_root,
                    self._sweep_roots(),
                    should_stop=lambda: self._stopped,
                    pacer=Pacer(_SWEEP_CPU_DUTY, wait=self._sweep_stop.wait),
                )
            finally:
                conn.close()
            apply = SweepApply(self.project_root, plan)
            for step in apply.steps():
                self._write_queue.put((2, next(self._write_seq), ("sweep_step", step)))
            self._write_queue.put(
                (2, next(self._write_seq), ("sweep_done", (apply, started)))
            )
        except Exception as exc:
            print(f"[scry watcher] error planning sweep: {exc}", file=sys.stderr)
            self._finish_sweep()

    def _finish_sweep(self) -> None:
        with self._rescan_lock:
            self._sweep_running = False
            self._last_sweep_time = time.monotonic()

    def _write_index_heartbeat(self) -> None:
        """Write the index-activity heartbeat file (ISO-8601 UTC timestamp).

        Called by _writer_loop after each successful DB write so consumers
        can distinguish "daemon alive but not indexing" from "daemon alive
        and actively indexing".  Never raises — a failed write is ignored.
        """
        if self._index_hb_path is None:
            return
        try:
            ts = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._index_hb_path.parent.mkdir(parents=True, exist_ok=True)
            self._index_hb_path.write_text(ts, encoding="utf-8")
        except Exception:
            pass

    def _writer_loop(self) -> None:
        """Single background thread: drain _write_queue with one persistent connection.

        Using one connection eliminates WAL write-lock contention that caused
        silent event drops when 100+ events fired simultaneously (the old
        per-event get_db() approach).
        """
        conn = get_db(self.db_path)
        # The current run of work without an empty queue, for the slow log.
        busy_since: Optional[float] = None
        busy: collections.Counter[str] = collections.Counter()
        try:
            while True:
                try:
                    _pri, _seq, item = self._write_queue.get(timeout=0.5)
                except queue.Empty:
                    if self._stopped:
                        break
                    continue
                if item is None:
                    # Sentinel from stop(): exit cleanly.
                    self._write_queue.task_done()
                    break
                kind, path_str = item
                started = time.monotonic()
                if busy_since is None:
                    busy_since = started
                busy[kind] += 1
                try:
                    if kind == "modify":
                        # Priority queue ensures the rescan (priority 0) runs
                        # before pending modify events (priority 1).  Process
                        # modify events normally — the rescan will update files
                        # written since the last surface() via mtime comparison,
                        # and modify events cover incremental writes in between.
                        path = Path(path_str)
                        if path.exists() and path.is_file():
                            result = reindex_file(conn, path, self.project_root)
                            # Only write the index heartbeat when markers were
                            # found.  Writing it unconditionally creates a
                            # feedback loop: the heartbeat file itself triggers
                            # a modify event, which reindexes the heartbeat
                            # (no markers), which re-writes the heartbeat, ad
                            # infinitum — saturating the write queue with
                            # no-op events.
                            if result.docs:
                                self._write_index_heartbeat()
                    elif kind == "delete":
                        if Path(path_str).is_file():
                            # Recreated while the delete sat in the queue.
                            self._retry.done(kind, path_str)
                            continue
                        try:
                            rel = str(Path(path_str).relative_to(self.project_root))
                            handle_file_deletion(conn, rel)
                            self._write_index_heartbeat()
                        except ValueError:
                            pass
                    elif kind == "subtree_delete":
                        # path_str is already a relative prefix (ends with /)
                        # A retried one may be stale: the folder can be back.
                        if not (
                            self._retry.is_retry(kind, path_str)
                            and (self.project_root / path_str).is_dir()
                        ):
                            handle_subtree_deletion(conn, path_str)
                            self._write_index_heartbeat()
                    elif kind == "sweep_step":
                        path_str(conn)
                    elif kind == "sweep_done":
                        _apply, _t0 = path_str
                        try:
                            _res = _apply.counts()
                            print(
                                f"[scry watcher] sweep complete: "
                                f"{_res['checked']} checked, {_res['changed']} changed, "
                                f"{_res['flagged_missing']} missing "
                                f"in {time.monotonic() - _t0:.1f}s",
                                file=sys.stderr,
                            )
                            if _res["changed"]:
                                self._write_index_heartbeat()
                        finally:
                            self._finish_sweep()
                    elif kind == "rescan":
                        from scry.service.surface import surface
                        _n_overflow = self._overflow_count
                        try:
                            surface(conn, project_root=self.project_root, force=False)
                            _msg = "rescan complete"
                            if _n_overflow > 0:
                                _msg += f" (after {_n_overflow} overflow event(s))"
                            print(f"[scry watcher] {_msg}", file=sys.stderr)
                            self._write_index_heartbeat()
                        finally:
                            # Always clear _rescan_pending and record completion
                            # time, even on failure.  Without clearing pending,
                            # a failed surface() leaves _rescan_pending=True
                            # forever, silently blocking all future overflow
                            # rescans.  Recording _last_rescan_time starts the
                            # cooldown window to prevent back-to-back rescans
                            # from starving modify events.  (v0.42.0 + v0.48.0)
                            with self._rescan_lock:
                                self._rescan_pending = False
                                self._last_rescan_time = time.monotonic()
                    if isinstance(path_str, str):
                        self._retry.done(kind, path_str)
                except Exception as exc:
                    # Reset the connection after any error so the writer loop
                    # can continue processing subsequent events.
                    #
                    # Without this, a "database is locked" OperationalError
                    # leaves the connection in a failed Python sqlite3
                    # transaction state.  Subsequent writes on the same
                    # connection silently do nothing — the implicit BEGIN has
                    # already been issued but the connection is in an error
                    # state that makes all DML no-ops until the connection is
                    # closed or rolled back.
                    try:
                        conn.rollback()
                    except Exception:
                        # Rollback itself failed — connection is unrecoverable.
                        # Reopen it so subsequent events can still be indexed.
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = get_db(self.db_path)
                    what = path_str if isinstance(path_str, str) else ""
                    if not self._retry.failed(kind, what, exc):
                        print(
                            f"[scry watcher] error processing {kind}:{what!r}: {exc}",
                            file=sys.stderr,
                        )
                finally:
                    took = time.monotonic() - started
                    if took >= _SLOW_EVENT_S and isinstance(path_str, str):
                        print(
                            f"[scry watcher] slow {kind}:{path_str!r} took "
                            f"{took:.1f}s, {self._write_queue.qsize()} queued",
                            file=sys.stderr,
                        )
                    if self._write_queue.empty():
                        run = time.monotonic() - busy_since
                        if run >= _SLOW_RUN_S and busy.total() > 1:
                            print(
                                f"[scry watcher] writer busy {run:.1f}s without "
                                f"a pause: {dict(busy)}",
                                file=sys.stderr,
                            )
                        busy_since = None
                        busy.clear()
                    self._write_queue.task_done()
        finally:
            conn.close()

    def flush(self) -> None:
        """Block until all queued events have been processed.

        Useful in tests: call after modifying files to ensure the writer
        thread has indexed them before making assertions.  A sweep that is
        still walking is waited for first.
        """
        sweeping = self._sweep_future
        if sweeping is not None:
            sweeping.result()
        self._write_queue.join()

    def cold_scan(self) -> None:
        from scry.service.surface import surface
        conn = get_db(self.db_path)
        try:
            before = conn.execute(
                "SELECT COUNT(*) AS n FROM scry__doc WHERE missing_since IS NULL"
            ).fetchone()["n"]
            result = surface(conn, project_root=self.project_root, force=False)
            after = conn.execute(
                "SELECT COUNT(*) AS n FROM scry__doc WHERE missing_since IS NULL"
            ).fetchone()["n"]
            delta = after - before
            flagged = len(result.get("flagged_missing", []))
            if delta > 0 or flagged > 0:
                print(
                    f"[scry watcher] cold scan: {result['files_scanned']} files scanned, "
                    f"{result['markers_indexed']} markers indexed "
                    f"(+{delta} net-new docs, {flagged} flagged missing)",
                    file=sys.stderr,
                )
                if delta > 5:
                    print(
                        f"[scry watcher] WARNING: {delta} markers were on disk but not indexed "
                        "— watcher may have been offline or drift occurred. "
                        "Run scry_surface to rebuild if counts seem wrong.",
                        file=sys.stderr,
                    )
        finally:
            conn.close()

    def try_promote(self) -> bool:
        """Re-attempt primary claim. Run cold scan if newly promoted."""
        if self.is_primary:
            return True
        if self.lock.claim():
            self.is_primary = True
            # Start writer thread if not already running (may not have been
            # started if this instance was created as a non-primary watcher).
            if self._writer_thread is None or not self._writer_thread.is_alive():
                self._writer_thread = threading.Thread(
                    target=self._writer_loop,
                    daemon=True,
                    name="scry-writer",
                )
                self._writer_thread.start()
            self.cold_scan()
            if self._observer is None:
                self._observer = _make_inotify_observer()
                self._observer.daemon = True
                if isinstance(self._observer, SingleFdInotifyObserver):
                    self._observer.overflow_callback = self._on_overflow
                self._observer.schedule(_Handler(self), str(self.project_root), recursive=True)
                self._observer.start()
            self._setup_existing_symlink_observers()  # uses _symlink_watches
            return True
        return False
