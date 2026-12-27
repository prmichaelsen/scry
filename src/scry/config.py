"""Configuration: project root detection, DB path, connection factory."""
from __future__ import annotations

import os
import sqlite3
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

EXCLUDED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "dist"})
DEBOUNCE_MS = 150
BINARY_SNIFF_BYTES = 512
# Files larger than this are not parsed for markers (v0.52.5).  A marker
# file is a hand-written document; a multi-megabyte file is a log or data
# dump that cannot be one.  Without a cap, an append-only log under a
# watched path (hundreds of MB of .jsonl) is re-read and re-parsed in full
# on every write event, which pins the writer thread at ~100% CPU.
MAX_INDEXABLE_FILE_BYTES = 4 * 1024 * 1024


def get_project_root(start: Path | None = None) -> Path:
    # Allow explicit override via env var (used by spawned daemon process).
    env_root = os.environ.get("SCRY_PROJECT_ROOT")
    if env_root:
        return Path(env_root).resolve()
    p = (start or Path.cwd()).resolve()
    while p != p.parent:
        if (p / ".scry").is_dir():
            return p
        p = p.parent
    return (start or Path.cwd()).resolve()


def get_scry_dir(project_root: Path | None = None) -> Path:
    root = project_root or get_project_root()
    return root / ".scry"


def get_db_path(project_root: Path | None = None) -> Path:
    return get_scry_dir(project_root) / "data" / "project.db"


def scry_data_dir_real(project_root: Path | None = None) -> str:
    """Fully resolved path of the scry data dir (project.db and its sidecars).

    ``.scry`` is often a symlink (reflection: ``.scry`` -> ``agent/drivers/@local/scry``),
    so the literal path and the real path differ; compare real paths.
    """
    return os.path.realpath(str(get_scry_dir(project_root) / "data"))


def is_scry_own_db_file(path: "Path | str", data_dir_real: str | None = None) -> bool:
    """True if ``path`` is the live index DB, a sidecar or a copy of it.

    The daemon holds SQLite connections on ``project.db`` / ``-wal`` / ``-shm``.
    POSIX drops ALL of a process's fcntl locks on a file when the process closes
    ANY descriptor for it, so a plain ``open()+close()`` of one of these files
    (an indexer sniffing for binary content, a body read) silently drops the
    daemon's SQLite DMS lock; the next opener then truncates ``-shm`` and the
    daemon dies with SIGBUS.  Nothing in the indexer may open these files.

    Matches by file name (``project.db*``, wherever it sits) or by real path
    under the resolved scry data dir (any name, symlinked or not).
    """
    name = os.path.basename(str(path))
    if name == "project.db" or name.startswith("project.db-") or name.startswith("project.db."):
        return True
    if data_dir_real:
        real = os.path.realpath(str(path))
        if real == data_dir_real or real.startswith(data_dir_real + os.sep):
            return True
    return False


def get_lock_path(project_root: Path | None = None) -> Path:
    return get_scry_dir(project_root) / "runtime" / "lock"


def get_heartbeat_path(project_root: Path | None = None) -> Path:
    """Path to the watcher-heartbeat file.

    The daemon writes an ISO-8601 UTC timestamp here every
    WATCHER_HEARTBEAT_INTERVAL_SECS seconds while it is alive.
    Consumers read this file to detect a stale (stopped) watcher.
    Path: .scry/runtime/watcher_heartbeat
    """
    return get_scry_dir(project_root) / "runtime" / "watcher_heartbeat"


def get_index_heartbeat_path(project_root: Path | None = None) -> Path:
    """Path to the index-activity heartbeat file.

    ScryWatcher._writer_loop writes an ISO-8601 UTC timestamp here after
    each successful DB write (modify, delete, rescan).  Consumers compare
    this with watcher_heartbeat to detect the failure mode where the daemon
    process is alive (fresh watcher_heartbeat) but the _writer_loop has
    stopped indexing file events.
    Path: .scry/runtime/index_heartbeat
    """
    return get_scry_dir(project_root) / "runtime" / "index_heartbeat"


def get_scripts_dir(project_root: Path | None = None) -> Path:
    return get_scry_dir(project_root) / "scripts"


MarkerMode = Literal["inline", "sidecar", "off"]

_VALID_MARKER_MODES: frozenset[str] = frozenset({"inline", "sidecar", "off"})


def get_marker_mode(project_root: Path | None = None) -> MarkerMode:
    """Read marker_mode from config.toml. Defaults to 'inline'."""
    config_path = get_scry_dir(project_root) / "config.toml"
    if not config_path.is_file():
        return "inline"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return "inline"
    mode = data.get("marker_mode", "inline")
    if mode not in _VALID_MARKER_MODES:
        return "inline"
    return mode  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Body mode + scope config
# ---------------------------------------------------------------------------

BodyMode = Literal["on", "scoped", "off"]

_VALID_BODY_MODES: frozenset[str] = frozenset({"on", "scoped", "off"})


@dataclass
class ScopeGlobs:
    """Include/exclude glob lists for a single scope dimension."""
    include: list[str] = field(default_factory=lambda: ["**"])
    exclude: list[str] = field(default_factory=list)


@dataclass
class BodyConfig:
    """Config for body FTS indexing (body_mode + [scope.body])."""
    mode: BodyMode = "on"
    scope: ScopeGlobs = field(default_factory=ScopeGlobs)
    # [scope.body_large]: files matching these globs may be up to
    # large_max_kb.  Empty include (the default) matches nothing.
    large: ScopeGlobs = field(default_factory=lambda: ScopeGlobs(include=[]))
    large_max_kb: int = 0


@dataclass
class MarkerScopes:
    """Per-marker-type scope config ([scope.entry/anchor/bind])."""
    entry: ScopeGlobs = field(default_factory=ScopeGlobs)
    anchor: ScopeGlobs = field(default_factory=ScopeGlobs)
    bind: ScopeGlobs = field(default_factory=ScopeGlobs)


def _parse_scope_globs(raw: object) -> ScopeGlobs:
    """Parse a [scope.X] table from TOML data into a ScopeGlobs."""
    if not isinstance(raw, dict):
        return ScopeGlobs()
    include = raw.get("include", ["**"])
    exclude = raw.get("exclude", [])
    if not isinstance(include, list):
        include = ["**"]
    if not isinstance(exclude, list):
        exclude = []
    return ScopeGlobs(include=list(include), exclude=list(exclude))


def _load_config_toml(project_root: Path | None) -> dict:
    config_path = get_scry_dir(project_root) / "config.toml"
    if not config_path.is_file():
        return {}
    try:
        return tomllib.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def get_body_config(project_root: Path | None = None) -> BodyConfig:
    """Read body_mode, [scope.body] and [scope.body_large]. Defaults to on."""
    data = _load_config_toml(project_root)
    mode = data.get("body_mode", "on")
    if mode not in _VALID_BODY_MODES:
        mode = "on"
    scope = _parse_scope_globs(data.get("scope", {}).get("body", {}))
    cfg = BodyConfig(mode=mode, scope=scope)  # type: ignore[arg-type]
    raw = data.get("scope", {}).get("body_large", {})
    if isinstance(raw, dict) and isinstance(raw.get("include"), list):
        cfg.large = _parse_scope_globs(raw)
        max_kb = raw.get("max_kb")
        if isinstance(max_kb, int):
            cfg.large_max_kb = max_kb
    return cfg


def get_marker_scopes(project_root: Path | None = None) -> MarkerScopes:
    """Read [scope.entry], [scope.anchor], [scope.bind] from config.toml."""
    data = _load_config_toml(project_root)
    scope = data.get("scope", {})
    return MarkerScopes(
        entry=_parse_scope_globs(scope.get("entry", {})),
        anchor=_parse_scope_globs(scope.get("anchor", {})),
        bind=_parse_scope_globs(scope.get("bind", {})),
    )


# ---------------------------------------------------------------------------
# Link fix config
# ---------------------------------------------------------------------------

LinkFixMode = Literal["off", "lint", "auto"]

_VALID_LINK_FIX_MODES: frozenset[str] = frozenset({"off", "lint", "auto"})


@dataclass
class LinkFixConfig:
    """Config for Markdown link checking and auto-fixing."""

    mode: LinkFixMode = "lint"
    skip_uncommitted: bool = False
    scope: ScopeGlobs = field(default_factory=ScopeGlobs)
    # When non-None, the config had an error; this is the message to record.
    config_error: str | None = None


def get_link_fix_config(project_root: Path | None = None) -> LinkFixConfig:
    """Read link_fix_mode and [scope.link_fix] from config.toml.

    Default mode is 'lint'.  A missing config file or unknown mode value
    produces a ``config_error`` on the returned object; the caller is
    responsible for recording that as a ``scry__warning`` row.
    """
    data = _load_config_toml(project_root)
    # Detect TOML parse failure (returned as {}) only when file exists
    config_path = get_scry_dir(project_root) / "config.toml"
    toml_parse_error: str | None = None
    if config_path.is_file():
        try:
            import tomllib as _tomllib
            _tomllib.loads(config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            toml_parse_error = f"config.toml parse error: {exc}"

    if toml_parse_error:
        return LinkFixConfig(mode="lint", config_error=toml_parse_error)

    # Accept link_fix_mode at both top-level and under [link_fix] table
    link_fix_data = data.get("link_fix", {})
    raw_mode = data.get("link_fix_mode", link_fix_data.get("mode", "lint"))
    config_error: str | None = None
    if raw_mode not in _VALID_LINK_FIX_MODES:
        config_error = (
            f"unknown link_fix_mode {raw_mode!r}; "
            f"valid values: off, lint, auto; falling back to lint"
        )
        raw_mode = "lint"

    skip_uncommitted = bool(link_fix_data.get("skip_uncommitted", False))
    scope = _parse_scope_globs(data.get("scope", {}).get("link_fix", {}))

    return LinkFixConfig(
        mode=raw_mode,  # type: ignore[arg-type]
        skip_uncommitted=skip_uncommitted,
        scope=scope,
        config_error=config_error,
    )


# ---------------------------------------------------------------------------
# Watch config
# ---------------------------------------------------------------------------


def get_watch_exclude_dirs(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] exclude_dirs list from config.toml.

    Returns a frozenset of directory paths (relative to project root,
    without trailing slash) that the file-system watcher should NOT
    register inotify watches for.  Excluding directories prevents kernel
    inotify IN_Q_OVERFLOW on large projects where high-churn operational
    directories (e.g. ``agent/runtime/tracks``) generate more events than
    the kernel queue can hold (default 16 384 events).

    When a directory is excluded from live watching, the daemon's cold
    scan (``surface(force=False)``) still picks up changes via mtime
    comparison on every overflow-triggered rescan, so no markers are
    permanently missed — they are indexed with higher latency.

    Example config.toml entry::

        [watch]
        exclude_dirs = [
            "agent/runtime/tracks",
        ]

    Returns an empty frozenset when the section is absent (safe default:
    watch the entire project tree).
    """
    data = _load_config_toml(project_root)
    watch = data.get("watch", {})
    dirs = watch.get("exclude_dirs", [])
    if not isinstance(dirs, list):
        return frozenset()
    # Normalise: strip leading/trailing slashes so comparison is consistent.
    return frozenset(str(d).strip("/") for d in dirs if isinstance(d, str))


def get_watch_exclude_filenames(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] exclude_filenames list from config.toml.

    Returns a frozenset of bare filenames (no path components) that the
    file-system watcher should silently ignore.  Used to suppress
    high-frequency operational files that never carry @scry.entry markers
    (e.g. dispatch-skip-count.txt, gate-log.jsonl) and would otherwise
    flood the kernel inotify event queue, causing IN_Q_OVERFLOW on
    projects with many active tracks.

    Example config.toml entry::

        [watch]
        exclude_filenames = [
            "dispatch-skip-count.txt",
            "gate-log.jsonl",
            "turn-budget.json",
            "status.yaml",
        ]

    Returns an empty frozenset when the section is absent (safe default:
    no extra exclusions beyond EXCLUDED_DIRS).
    """
    data = _load_config_toml(project_root)
    watch = data.get("watch", {})
    names = watch.get("exclude_filenames", [])
    if not isinstance(names, list):
        return frozenset()
    return frozenset(str(n) for n in names if isinstance(n, str))


def get_scan_exclude_dirs(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] scan_exclude_dirs from config.toml.

    Returns directory paths (relative to project root, no trailing slash) that
    ``surface()`` should skip during index scans.  This is intentionally
    separate from ``get_watch_exclude_dirs()``: watch exclusions are about
    preventing inotify IN_Q_OVERFLOW from high-churn directories; scan
    exclusions are about not spending minutes re-walking external project trees
    that have their own scry daemons and are not expected to carry this
    project's markers.

    **When ``scan_exclude_dirs`` is absent from config.toml**, the function
    falls back to ``get_watch_exclude_dirs()`` so existing configs that only
    set ``exclude_dirs`` keep the previous behavior unchanged.

    Example config.toml entry (opt-in selective scanning)::

        [watch]
        # Watch exclusion: high-churn dirs that must not be inotify-watched.
        exclude_dirs = ["agent/projects", "agent/runtime/tracks"]

        # Scan exclusion: external project trees that need not be scanned
        # by THIS daemon (each has its own scry daemon).  Tracks tree is
        # intentionally NOT listed here so periodic rescans still index
        # wake reports, lessons, and other markers under tracks/.
        scan_exclude_dirs = ["agent/projects"]

    Returns an empty frozenset when both keys are absent (safe default:
    scan everything).
    """
    data = _load_config_toml(project_root)
    watch = data.get("watch", {})
    if "scan_exclude_dirs" in watch:
        dirs = watch.get("scan_exclude_dirs", [])
        if not isinstance(dirs, list):
            return frozenset()
        return frozenset(str(d).strip("/") for d in dirs if isinstance(d, str))
    # Backward-compat fallback: if scan_exclude_dirs is not set, behave as
    # before (use the same exclusion as watch).
    return get_watch_exclude_dirs(project_root)


def get_scan_exclude_subdir_names(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] scan_exclude_subdir_names from config.toml.

    Bare directory *names* (not paths) that the scan walks (``surface()`` and
    the periodic sweep) prune wherever they appear -- build output such as
    ``build``, ``Library`` or ``worktrees`` that the built-in
    ``EXCLUDED_DIRS`` does not cover.  Opt-in: empty when the key is absent,
    so existing configs behave exactly as before.

    Example::

        [watch]
        scan_exclude_subdir_names = ["build", "coverage", "Library"]
    """
    data = _load_config_toml(project_root)
    names = data.get("watch", {}).get("scan_exclude_subdir_names", [])
    if not isinstance(names, list):
        return frozenset()
    return frozenset(str(n).strip("/") for n in names if isinstance(n, str) and n.strip("/"))


def get_scan_project_dirs(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] scan_project_dirs from config.toml.

    Directories (relative to the project root) whose immediate children are
    independent sub-projects -- typically symlinks to sibling repos, e.g.
    ``agent/projects``.  Each child is scanned as its own root: its own
    ``.gitignore``/``.scryignore`` apply, the *parent* project's ignore rules
    do not (a parent that gitignores ``agent/projects/`` would otherwise hide
    every linked repo), directory symlinks at the child level are followed,
    and files keep their apparent ``<dir>/<child>/...`` paths (never the
    resolved real path), so a linked repo cannot create duplicate rows.
    Dangling child symlinks are skipped.  Scan only: no watches are added.
    Opt-in: empty when the key is absent.

    Example::

        [watch]
        scan_project_dirs = ["agent/projects"]
    """
    data = _load_config_toml(project_root)
    dirs = data.get("watch", {}).get("scan_project_dirs", [])
    if not isinstance(dirs, list):
        return frozenset()
    return frozenset(str(d).strip("/") for d in dirs if isinstance(d, str) and d.strip("/"))


def project_child_roots(project_root: Path, project_dirs: "frozenset[str]") -> list[str]:
    """Relative paths of every walkable child under each scan_project_dirs entry.

    Children are directories (symlinks to directories included).  Dangling
    symlinks, files and dot-directories are skipped.  Sorted for determinism.
    """
    out: list[str] = []
    for pd in sorted(project_dirs):
        base = os.path.join(str(project_root), pd)
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for n in names:
            if n.startswith("."):
                continue
            if os.path.isdir(os.path.join(base, n)):
                out.append(f"{pd}/{n}")
    return out


def get_watch_exclude_subdir_names(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] exclude_subdir_names list from config.toml.

    Returns a frozenset of bare directory *names* (not full paths) that the
    file-system watcher should never register with the kernel inotify API,
    wherever they appear in the project tree.  Unlike ``exclude_dirs``, which
    matches a fixed relative path from the project root, these names match
    any directory at any depth whose basename equals one of the listed names.

    When this set is non-empty ``ScryWatcher._schedule_watches()`` falls back
    from a single recursive ``observer.schedule(recursive=True)`` call to a
    manual depth-first walk that skips matching directories before passing
    them to the kernel.  This prevents IN_Q_OVERFLOW from high-churn runtime
    directories (e.g. ``.instances/``) that exist under many parent paths
    without requiring the caller to enumerate every parent.

    Note: dot-directories (names starting with ``"."``) are always skipped by
    the recursive walk regardless of this setting.  ``.instances`` therefore
    does not need to be listed here, but adding it is harmless and documents
    intent.

    Example config.toml entry::

        [watch]
        exclude_subdir_names = [".instances"]

    Returns an empty frozenset when the section or key is absent (safe
    default: no additional name-based exclusions).
    """
    data = _load_config_toml(project_root)
    watch = data.get("watch", {})
    names = watch.get("exclude_subdir_names", [])
    if not isinstance(names, list):
        return frozenset()
    return frozenset(str(n) for n in names if isinstance(n, str))


def get_watch_respect_ignore_dirs(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] respect_ignore_files_in from config.toml (default empty).

    Folders (relative to the project root) under which the watcher applies
    .gitignore/.scryignore as ``surface()`` and the sweep do: an ignored
    folder gets no watch and an event for an ignored file is dropped.  Linked
    projects under scan_project_dirs do this whatever the setting.
    """
    data = _load_config_toml(project_root)
    dirs = data.get("watch", {}).get("respect_ignore_files_in", [])
    if not isinstance(dirs, list):
        return frozenset()
    return frozenset(d.strip("/") for d in dirs if isinstance(d, str) and d.strip("/"))


def get_watch_track_tree_dirs(project_root: Path | None = None) -> frozenset[str]:
    """Read [watch] watch_track_tree_dirs from config.toml.

    Returns relative paths that should use per-track selective watching
    instead of a full recursive watch or full exclusion.  For each listed
    directory the daemon registers:

    - One non-recursive watch on the tree root to detect new track dirs.
    - Per existing track subdir: non-recursive on the track root (wake.md,
      canary.md), recursive on track/reports/, and non-recursive on
      track/inbox/.

    This pattern suits the ACP ``agent/runtime/tracks/`` tree: markers live
    in reports/ and the track root, while high-churn operational state lives
    in .instances/ (never watched).

    Example config.toml entry::

        [watch]
        watch_track_tree_dirs = ["agent/runtime/tracks"]

    Returns an empty frozenset when the section or key is absent.
    """
    data = _load_config_toml(project_root)
    watch = data.get("watch", {})
    dirs = watch.get("watch_track_tree_dirs", [])
    if not isinstance(dirs, list):
        return frozenset()
    return frozenset(str(d).strip("/") for d in dirs if isinstance(d, str))


def get_periodic_rescan_s(project_root: Path | None = None) -> int:
    """Read [watch] periodic_rescan_s from config.toml.

    Returns the interval (in seconds) between automatic full rescans triggered
    by the daemon's background timer.  When non-zero, the daemon schedules a
    ``surface(force=False)`` every ``periodic_rescan_s`` seconds regardless of
    inotify overflow signals.

    This is the primary mechanism for indexing changes in directories listed in
    ``exclude_dirs``: those directories have no inotify watches, so changes are
    only detected during a full rescan.  Set this to a value shorter than the
    health-probe timeout (120 s) to ensure excluded directories like
    ``agent/runtime/tracks`` stay indexed with acceptable latency.

    Example config.toml entry::

        [watch]
        periodic_rescan_s = 60   # rescan every 60 s for excluded-dir coverage

    Returns 0 (disabled) when the section or key is absent.
    """
    data = _load_config_toml(project_root)
    watch = data.get("watch", {})
    try:
        v = int(watch.get("periodic_rescan_s", 0))
    except (TypeError, ValueError):
        v = 0
    return max(0, v)


def _write_link_fix_config_error(
    conn: "sqlite3.Connection",
    message: str,
    project_root: Path | None = None,
) -> None:
    """Write a link_fix_config_error warning to scry__warning (idempotent)."""
    scry_dir = get_scry_dir(project_root)
    config_path = str(scry_dir / "config.toml")
    # Remove any prior config error warning for the same file first
    conn.execute(
        "DELETE FROM scry__warning WHERE kind = 'link_fix_config_error' AND file_path = ?",
        (config_path,),
    )
    conn.execute(
        """
        INSERT INTO scry__warning(kind, marker_kind, marker_id, file_path, message)
        VALUES ('link_fix_config_error', 'config', NULL, ?, ?)
        """,
        (config_path, message),
    )


def get_db(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # timeout=30: Python-level busy handler (seconds).
    # PRAGMA busy_timeout: SQLite C-level timeout (milliseconds).
    # Both are set because WAL write-lock acquisition can go through
    # either path depending on SQLite build and platform. Under
    # concurrent wake load (3-5 scry serve processes sharing one DB),
    # 10 s was too short for write-lock contention — 30 s covers the
    # observed worst case without masking actual errors.
    #
    # check_same_thread=False: connections returned by this factory are
    # used in several multi-threaded contexts — the daemon uses one
    # write connection shared across handler threads (serialised by
    # DaemonServer._write_lock), and the watcher creates connections in
    # debounce-timer threads.  Python's thread-ownership check would
    # raise ProgrammingError for every daemon handler thread call if
    # left at the True default.  Callers that share a connection across
    # threads must serialise access themselves.
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    return conn


def get_db_readonly(db_path: Path | None = None) -> sqlite3.Connection:
    """Open project.db in read-only WAL mode (A2 §2.3 direct-reads).

    MCP-server-side queries use this function; only the daemon uses
    get_db() for write connections.  A read-only connection never
    contends with the daemon's write lock.

    Returns a regular read-write connection when the DB file does not
    yet exist (daemon hasn't initialised it) so queries degrade
    gracefully instead of crashing.
    """
    path = db_path or get_db_path()
    if not path.exists():
        # DB not yet created by the daemon; fall back to read-write so
        # the connection factory doesn't raise on a fresh project.
        return get_db(db_path)
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    return conn
