"""Single-fd inotify observer — Linux-only replacement for watchdog's Observer.

watchdog's InotifyObserver creates one InotifyEmitter thread per
observer.schedule() call. With ~480 schedule() calls (per-track targeted
watches for a 160-track project), this spawns ~530 threads that all poll the
same inotify fd, burning ~90% of a CPU core on context-switching overhead
alone.

This module replaces that threading model: one inotify fd, many watch
descriptors, one reader thread. CPU drops from ~90% to <5% idle.

Interface matches the watchdog.Observer subset used by ScryWatcher:
  - schedule(handler, path, recursive) -> _IWatch
  - unschedule(_IWatch)
  - start() / stop() / join(timeout)
  - daemon attribute (accepted but ignored; reader thread is always daemon)

Additional:
  - overflow_callback: set to watcher._on_overflow before start(). Called
    when IN_Q_OVERFLOW arrives (wd == -1) so the watcher can schedule a
    recovery rescan.

Non-Linux: AVAILABLE = False. ScryWatcher falls back to watchdog.Observer.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import select
import struct
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

AVAILABLE: bool = sys.platform == "linux"

# ---------------------------------------------------------------------------
# inotify constants
# ---------------------------------------------------------------------------
IN_ACCESS       = 0x00000001
IN_MODIFY       = 0x00000002
IN_ATTRIB       = 0x00000004
IN_CLOSE_WRITE  = 0x00000008
IN_CLOSE_NOWRITE = 0x00000010
IN_OPEN         = 0x00000020
IN_MOVED_FROM   = 0x00000040
IN_MOVED_TO     = 0x00000080
IN_CREATE       = 0x00000100
IN_DELETE       = 0x00000200
IN_DELETE_SELF  = 0x00000400
IN_MOVE_SELF    = 0x00000800
IN_Q_OVERFLOW   = 0x00004000
IN_IGNORED      = 0x00008000
IN_ONLYDIR      = 0x01000000
IN_ISDIR        = 0x40000000
IN_NONBLOCK     = 0x00000800
IN_CLOEXEC      = 0x00080000

# Mask used for all watches: close-after-write, creates, deletes, moves.
# IN_CLOSE_WRITE is preferred over IN_MODIFY: fires once per write session
# (when the file is completely written and closed), preventing repeated
# reindex calls for files built up in multiple write() calls.
_WATCH_MASK: int = (
    IN_CLOSE_WRITE
    | IN_MOVED_FROM
    | IN_MOVED_TO
    | IN_CREATE
    | IN_DELETE
    | IN_DELETE_SELF
    | IN_MOVE_SELF
)

# inotify event struct: wd(i32) mask(u32) cookie(u32) len(u32) [name]
_EVENT_HEADER = struct.Struct("iIII")
_EVENT_HEADER_SIZE = _EVENT_HEADER.size  # 16 bytes

# Read buffer size: enough for many events at once.
_READ_BUF = 65536

# ---------------------------------------------------------------------------
# ctypes wrappers (loaded lazily — only on Linux)
# ---------------------------------------------------------------------------
_libc: Optional[ctypes.CDLL] = None


def _ensure_libc() -> ctypes.CDLL:
    global _libc
    if _libc is None:
        lib_name = ctypes.util.find_library("c") or "libc.so.6"
        _libc = ctypes.CDLL(lib_name, use_errno=True)
        _libc.inotify_init1.restype = ctypes.c_int
        _libc.inotify_init1.argtypes = [ctypes.c_int]
        _libc.inotify_add_watch.restype = ctypes.c_int
        _libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        _libc.inotify_rm_watch.restype = ctypes.c_int
        _libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
    return _libc


def _inotify_init1(flags: int = 0) -> int:
    lib = _ensure_libc()
    fd = lib.inotify_init1(flags)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), "inotify_init1")
    return fd


def _inotify_add_watch(fd: int, path: bytes, mask: int) -> int:
    lib = _ensure_libc()
    wd = lib.inotify_add_watch(fd, path, ctypes.c_uint32(mask))
    if wd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), f"inotify_add_watch({path!r})")
    return wd


def _inotify_rm_watch(fd: int, wd: int) -> None:
    lib = _ensure_libc()
    ret = lib.inotify_rm_watch(fd, ctypes.c_int(wd))
    if ret < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), f"inotify_rm_watch(wd={wd})")


# ---------------------------------------------------------------------------
# Minimal event objects — same interface as watchdog's FileSystemEvent
# ---------------------------------------------------------------------------

class _FileEvent:
    """File/directory created, modified, or deleted."""
    __slots__ = ("src_path", "is_directory")

    def __init__(self, src_path: str, is_directory: bool = False) -> None:
        self.src_path = src_path
        self.is_directory = is_directory


class _MoveEvent:
    """File/directory renamed or moved."""
    __slots__ = ("src_path", "dest_path", "is_directory")

    def __init__(self, src_path: str, dest_path: str, is_directory: bool = False) -> None:
        self.src_path = src_path
        self.dest_path = dest_path
        self.is_directory = is_directory


# ---------------------------------------------------------------------------
# _IWatch — returned by schedule(), accepted by unschedule()
# ---------------------------------------------------------------------------

@dataclass
class _IWatch:
    """Handle for a scheduled watch set.

    ``wds`` contains all watch descriptors registered for this schedule()
    call, including those dynamically added for newly created subdirectories
    under recursive watches. ``unschedule()`` removes all of them.
    """
    path: str
    recursive: bool
    wds: list[int] = field(default_factory=list)
    # Lock guards wds — _add_new_subdir_watch() runs on the reader thread
    # while stop() may iterate wds from another thread.
    lock: threading.Lock = field(default_factory=threading.Lock)


# ---------------------------------------------------------------------------
# SingleFdInotifyObserver
# ---------------------------------------------------------------------------

class SingleFdInotifyObserver:
    """One inotify fd + one reader thread for all watched paths.

    Drops watchdog's one-thread-per-schedule() model. On a 160-track
    reflection project, this reduces inotify-related threads from ~530 to 1.

    Usage::

        obs = SingleFdInotifyObserver()
        obs.overflow_callback = watcher._on_overflow
        obs.daemon = True           # accepted but ignored
        watch = obs.schedule(handler, "/some/path", recursive=True)
        obs.start()
        ...
        obs.unschedule(watch)
        obs.stop()
        obs.join(timeout=2)
    """

    def __init__(self) -> None:
        # Open the inotify fd immediately so schedule() can call
        # inotify_add_watch() before start().  watchdog's Observer supports
        # schedule()-before-start(); our implementation must too because
        # ScryWatcher calls _schedule_watches() → schedule() before start().
        if AVAILABLE:
            self._fd: int = _inotify_init1(IN_CLOEXEC | IN_NONBLOCK)
        else:
            self._fd = -1
        # wd → (dir_path, handler, is_recursive_root, _IWatch)
        self._wd_info: dict[int, tuple[str, Any, bool, _IWatch]] = {}
        # path → wd (dedup: re-watch same path returns existing wd)
        self._path_to_wd: dict[str, int] = {}
        self._lock = threading.RLock()
        self._reader_thread: Optional[threading.Thread] = None
        self._stopped: bool = False
        self.daemon: bool = True  # accepted; reader thread is always daemon
        # Pending IN_MOVED_FROM cookies: cookie → (src_path, is_dir, handler)
        self._move_cookies: dict[int, tuple[str, bool, Any]] = {}
        # Called on IN_Q_OVERFLOW (set by ScryWatcher before start())
        self.overflow_callback: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def schedule(self, handler: Any, path: str, recursive: bool = False) -> _IWatch:
        """Register inotify watches for path; return a handle for unschedule().

        ``recursive=True``: walks existing subdirectories and adds watches on
        each. Future subdirectories created under any recursive watch are added
        automatically via IN_CREATE|IN_ISDIR events on the reader thread.
        """
        watch = _IWatch(path=path, recursive=recursive)
        path_obj = Path(path)
        if not path_obj.exists():
            return watch  # path doesn't exist yet — periodic rescan covers it
        # Register the root dir
        wd = self._add_wd(path, handler, recursive_root=recursive, iwatch=watch)
        if wd >= 0:
            with watch.lock:
                watch.wds.append(wd)
        # For recursive: walk existing subdirs and add watches
        if recursive and path_obj.is_dir():
            self._walk_and_add(path, handler, watch)
        return watch

    def unschedule(self, watch: _IWatch) -> None:
        """Remove all watch descriptors registered for this watch handle."""
        with watch.lock:
            wds = list(watch.wds)
            watch.wds.clear()
        with self._lock:
            for wd in wds:
                info = self._wd_info.pop(wd, None)
                if info:
                    self._path_to_wd.pop(info[0], None)
                try:
                    if self._fd >= 0:
                        _inotify_rm_watch(self._fd, wd)
                except OSError:
                    pass  # already removed (IN_IGNORED) or stale

    def start(self) -> None:
        """Start the reader thread. inotify fd is already open from __init__."""
        if not AVAILABLE:
            raise RuntimeError("SingleFdInotifyObserver is Linux-only")
        if self._fd < 0:
            # Defensive: re-open fd if it was somehow closed before start().
            self._fd = _inotify_init1(IN_CLOEXEC | IN_NONBLOCK)
        self._stopped = False
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            daemon=True,
            name="scry-inotify",
        )
        self._reader_thread.start()

    def stop(self) -> None:
        """Signal the reader thread to stop."""
        self._stopped = True
        # Closing the fd wakes any blocked select/read.
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1

    def join(self, timeout: Optional[float] = None) -> None:
        """Wait for the reader thread to exit."""
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=timeout)
            self._reader_thread = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _add_wd(
        self,
        path: str,
        handler: Any,
        recursive_root: bool,
        iwatch: _IWatch,
    ) -> int:
        """Add a single non-recursive inotify watch. Returns wd or -1."""
        if self._fd < 0:
            return -1
        with self._lock:
            existing = self._path_to_wd.get(path)
            if existing is not None:
                return existing  # already watching — reuse
        try:
            wd = _inotify_add_watch(self._fd, path.encode(), _WATCH_MASK)
        except OSError as exc:
            print(
                f"[scry inotify] WARNING: could not watch {path!r}: {exc}",
                file=sys.stderr,
            )
            return -1
        with self._lock:
            self._wd_info[wd] = (path, handler, recursive_root, iwatch)
            self._path_to_wd[path] = wd
        return wd

    def _walk_and_add(self, root: str, handler: Any, iwatch: _IWatch) -> None:
        """Walk existing subdirectories of root and register non-recursive watches."""
        try:
            for dirpath, dirnames, _ in os.walk(root):
                # Skip dot directories in-place (also prunes walk)
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for d in dirnames:
                    subdir = os.path.join(dirpath, d)
                    wd = self._add_wd(subdir, handler, recursive_root=True, iwatch=iwatch)
                    if wd >= 0:
                        with iwatch.lock:
                            iwatch.wds.append(wd)
        except OSError:
            pass

    def _add_new_subdir_watch(self, dir_path: str, handler: Any, iwatch: _IWatch) -> None:
        """Called from reader thread when a new dir is created under a recursive watch.

        The kernel reports a directory's creation before this thread has
        added a watch on it, so anything written into it (or into a
        subdirectory of it) in between produces no event.  After the watch is
        in place the directory is therefore listed, and every file already
        there is reported to the handler as created.  Each directory's watch
        is added before that directory is listed, so a file cannot slip
        between the two.
        """
        if self._skip_dir(handler, dir_path):
            return
        wd = self._add_wd(dir_path, handler, recursive_root=True, iwatch=iwatch)
        if wd < 0:
            return
        with iwatch.lock:
            iwatch.wds.append(wd)
        self._walk_new_dir(dir_path, handler, iwatch)

    @staticmethod
    def _skip_dir(handler: Any, path: str) -> bool:
        """True if the handler excludes the directory *path*."""
        excluded = getattr(handler, "_excluded", None)
        if excluded is None:
            return False
        try:
            return bool(excluded(path, is_directory=True))
        except Exception:
            return False

    def refresh(self) -> None:
        """Watch directories under recursive watches that have none yet.

        A directory created while it was ignored is left unwatched; this
        picks it up once the ignore rules change.
        """
        with self._lock:
            roots = {
                id(iwatch): (iwatch, handler)
                for _path, handler, _recursive, iwatch in self._wd_info.values()
                if iwatch.recursive
            }
        for iwatch, handler in roots.values():
            for dirpath, dirnames, _ in os.walk(iwatch.path):
                kept = []
                for d in dirnames:
                    sub = os.path.join(dirpath, d)
                    if d.startswith(".") or self._skip_dir(handler, sub):
                        continue
                    kept.append(d)
                    with self._lock:
                        if sub in self._path_to_wd:
                            continue
                    wd = self._add_wd(sub, handler, recursive_root=True, iwatch=iwatch)
                    if wd >= 0:
                        with iwatch.lock:
                            iwatch.wds.append(wd)
                dirnames[:] = kept

    def _walk_new_dir(self, root: str, handler: Any, iwatch: _IWatch) -> None:
        """Watch every subdirectory under root and report the files found."""
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                kept = []
                for d in dirnames:
                    sub = os.path.join(dirpath, d)
                    if d.startswith(".") or self._skip_dir(handler, sub):
                        continue
                    kept.append(d)
                    wd = self._add_wd(sub, handler, recursive_root=True, iwatch=iwatch)
                    if wd >= 0:
                        with iwatch.lock:
                            iwatch.wds.append(wd)
                dirnames[:] = kept
                # Listing happens in os.walk before the watches on `kept` are
                # added, but those directories are walked after this point, so
                # their own listing comes after their watch.
                for f in filenames:
                    try:
                        handler.on_created(_FileEvent(os.path.join(dirpath, f), is_directory=False))
                    except Exception:
                        pass
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Reader thread
    # ------------------------------------------------------------------

    def _reader_loop(self) -> None:
        """Single background thread: read inotify events and dispatch."""
        while not self._stopped:
            try:
                rlist, _, _ = select.select([self._fd], [], [], 0.5)
            except (OSError, ValueError, select.error):
                break
            if self._stopped:
                break
            if not rlist:
                continue
            try:
                data = os.read(self._fd, _READ_BUF)
            except BlockingIOError:
                continue
            except OSError:
                break
            if data:
                self._parse_and_dispatch(data)
        # Drain any stale move cookies
        self._move_cookies.clear()

    def _parse_and_dispatch(self, data: bytes) -> None:
        """Parse inotify event buffer and dispatch each event."""
        offset = 0
        total = len(data)
        while offset + _EVENT_HEADER_SIZE <= total:
            wd, mask, cookie, name_len = _EVENT_HEADER.unpack_from(data, offset)
            offset += _EVENT_HEADER_SIZE
            name_bytes = b""
            if name_len > 0:
                name_bytes = data[offset : offset + name_len].split(b"\x00", 1)[0]
            offset += name_len
            self._dispatch_one(wd, mask, cookie, name_bytes.decode("utf-8", errors="replace"))

    def _dispatch_one(self, wd: int, mask: int, cookie: int, name: str) -> None:
        """Dispatch one inotify event."""
        # IN_Q_OVERFLOW: wd is -1, kernel dropped events
        if mask & IN_Q_OVERFLOW:
            print(
                "[scry inotify] IN_Q_OVERFLOW — events dropped; scheduling recovery rescan",
                file=sys.stderr,
            )
            if self.overflow_callback is not None:
                self.overflow_callback()
            return

        # IN_IGNORED: watch was auto-removed (after IN_DELETE_SELF / inotify_rm_watch)
        if mask & IN_IGNORED:
            with self._lock:
                info = self._wd_info.pop(wd, None)
                if info:
                    self._path_to_wd.pop(info[0], None)
            return

        with self._lock:
            info = self._wd_info.get(wd)
        if info is None:
            return  # stale / already unscheduled

        dir_path, handler, is_recursive_root, iwatch = info
        is_dir = bool(mask & IN_ISDIR)
        path = os.path.join(dir_path, name) if name else dir_path

        # IN_DELETE_SELF / IN_MOVE_SELF: watched directory gone
        if mask & (IN_DELETE_SELF | IN_MOVE_SELF):
            with self._lock:
                self._wd_info.pop(wd, None)
                self._path_to_wd.pop(dir_path, None)
            # Fire deleted event so the handler can clean up
            try:
                handler.on_deleted(_FileEvent(dir_path, is_directory=True))
            except Exception:
                pass
            return

        # IN_MOVED_FROM: start of a rename — buffer src path by cookie
        if mask & IN_MOVED_FROM:
            self._move_cookies[cookie] = (path, is_dir, handler)
            # Also handle the case where the paired IN_MOVED_TO never arrives
            # (file moved outside the watched tree) — handled below on timeout.
            # For now, just buffer and wait for IN_MOVED_TO.
            # Fire a delete event immediately too, so the index stays consistent
            # if IN_MOVED_TO never arrives (file left the watch tree).
            try:
                handler.on_deleted(_FileEvent(path, is_directory=is_dir))
            except Exception:
                pass
            return

        # IN_MOVED_TO: end of a rename — look up buffered src path
        if mask & IN_MOVED_TO:
            buffered = self._move_cookies.pop(cookie, None)
            if buffered:
                src_path, src_is_dir, _h = buffered
                try:
                    handler.on_moved(_MoveEvent(src_path, path, src_is_dir or is_dir))
                except Exception:
                    pass
            else:
                # Only destination visible (file moved in from outside watched tree)
                try:
                    handler.on_created(_FileEvent(path, is_directory=is_dir))
                except Exception:
                    pass
            # For recursive watches: add watch on the new directory
            if is_dir and is_recursive_root:
                self._add_new_subdir_watch(path, handler, iwatch)
            return

        # IN_CREATE
        if mask & IN_CREATE:
            try:
                handler.on_created(_FileEvent(path, is_directory=is_dir))
            except Exception:
                pass
            # For recursive watches: add watch on the new directory
            if is_dir and is_recursive_root:
                self._add_new_subdir_watch(path, handler, iwatch)
            return

        # IN_DELETE
        if mask & IN_DELETE:
            try:
                handler.on_deleted(_FileEvent(path, is_directory=is_dir))
            except Exception:
                pass
            return

        # IN_CLOSE_WRITE (file completed write)
        if mask & IN_CLOSE_WRITE:
            try:
                handler.on_modified(_FileEvent(path, is_directory=False))
            except Exception:
                pass
            return
