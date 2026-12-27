# @scry.entry
# id: code.scry-locked-write-retry~4a8e0d47
# kind: code
# status: active
# weight: 0.5
# tags: ["topic:scry", "scry", "topic:watcher", "watcher", "topic:sqlite", "sqlite"]
# summary: >
#   Queues a watcher file event again, after a short wait, when its index write
#   failed because the database was locked or busy. Bounded: after the last
#   attempt the file is left to the periodic sweep and its path is logged.
#   Also: database is locked, database is busy, retry, dropped event, writer
#   thread, WriteRetry.
# rationale: >
#   A dropped write left the file unindexed until the next sweep, 60 s or more.
# applies: changing the writer loop's error handling, debugging a file indexed only by the sweep
# seeded_questions:
#   - "What happens when a watcher write fails with database is locked?"
#   - "scry retry locked database"
# @scry.entry.end
"""Retry of watcher file events whose write failed on a locked database."""
from __future__ import annotations

import sqlite3
import sys
import threading
from typing import Callable

#: Waits before each further attempt. Every attempt also waits out the
#: connection's busy timeout, so these cover a lock held for over two minutes.
RETRY_DELAYS_S: tuple[float, ...] = (1.0, 5.0, 15.0)

#: Events that are safe to run again: each re-reads the disk when it runs.
RETRYABLE_KINDS = ("modify", "delete", "subtree_delete")


def is_locked_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


class WriteRetry:
    """Tracks failed events and puts them back on the writer queue later."""

    def __init__(self, enqueue: Callable[[str, str], None]) -> None:
        self._enqueue = enqueue
        self._lock = threading.Lock()
        self._attempts: dict[tuple[str, str], int] = {}
        self._timers: dict[tuple[str, str], threading.Timer] = {}
        self._stopped = False

    def is_retry(self, kind: str, path: str) -> bool:
        with self._lock:
            return (kind, path) in self._attempts

    def done(self, kind: str, path: str) -> None:
        """The event ran: forget its failures."""
        with self._lock:
            self._attempts.pop((kind, path), None)

    def failed(self, kind: str, path: str, exc: BaseException) -> bool:
        """Schedule another attempt. False means the caller reports the error."""
        if kind not in RETRYABLE_KINDS or not is_locked_error(exc):
            self.done(kind, path)
            return False
        key = (kind, path)
        with self._lock:
            if self._stopped:
                return False
            if key in self._timers:
                return True  # one already on its way
            attempt = self._attempts.get(key, 0)
            if attempt >= len(RETRY_DELAYS_S):
                del self._attempts[key]
                print(
                    f"[scry watcher] giving up on {kind}:{path!r} after "
                    f"{attempt} retries, left to the sweep: {exc}",
                    file=sys.stderr,
                )
                return True
            self._attempts[key] = attempt + 1
            timer = threading.Timer(RETRY_DELAYS_S[attempt], self._fire, args=(key,))
            timer.daemon = True
            self._timers[key] = timer
            timer.start()
        return True

    def _fire(self, key: tuple[str, str]) -> None:
        with self._lock:
            self._timers.pop(key, None)
            if self._stopped:
                return
        self._enqueue(*key)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
