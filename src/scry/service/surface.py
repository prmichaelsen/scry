"""scry_surface — batch re-index of project files.

Also exposes shared upsert helpers used by the watcher daemon.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class RebuildAbortedError(RuntimeError):
    """Raised when surface(rebuild=True) aborts due to a safety guard.

    Currently raised when the new database has fewer docs than the predecessor
    and --force was not passed (doc-count regression guard).
    """
    pass

from scry.service.body_guard import (
    blank_body,
    is_ignored,
    is_secret_path,
    purge_forbidden_bodies,
)
from scry.config import (
    BINARY_SNIFF_BYTES,
    EXCLUDED_DIRS,
    MAX_INDEXABLE_FILE_BYTES,
    BodyConfig,
    LinkFixConfig,
    MarkerScopes,
    ScopeGlobs,
    _write_link_fix_config_error,
    get_body_config,
    get_link_fix_config,
    get_marker_scopes,
    get_project_root,
    is_scry_own_db_file,
    scry_data_dir_real,
    get_scan_exclude_dirs,
    get_scan_exclude_subdir_names,
    get_scan_project_dirs,
    project_child_roots,
    get_watch_exclude_dirs,
    get_watch_exclude_filenames,
)
from scry.domain.markers import (
    AnchorMarker,
    BindMarker,
    DocMarker,
    ParseResult,
    content_hash,
    parse_markers,
)

# ---------------------------------------------------------------------------
# scry__file exclusions
# ---------------------------------------------------------------------------

_FILE_EXCLUDED_EXTENSIONS = frozenset({
    ".jsonl", ".lock", ".timestamp", ".pyc", ".png", ".jpg", ".jpeg",
    ".webp", ".svg", ".so", ".pyi", ".f90", ".ipynb", ".parquet",
    # JSON files are rarely useful for FTS — package manifests, API
    # responses, and lock files dominate; exclude to control DB size.
    ".json",
})

_FILE_EXCLUDED_PATH_SEGMENTS = frozenset({
    "node_modules", ".venv", ".git", "agent/drivers", "dist", "build", "__pycache__",
    # Ephemeral wake artifacts (system prompts, wakes/) change every session
    # and balloon scry__file without any search value.
    "agent/runtime/wakes",
    # Wake reports: append-only, structured, searched by marker not body FTS.
    # 15,410 files / 38.9 MB on the reflection project. No body-FTS recall value.
    "agent/reports",
    # Track communication files: inbox messages, followups, .consumed archives.
    # Searched by marker; body FTS adds ~4 MB with no recall value.
    "inbox",
    "followup",
    ".consumed",
    ".completed",
})

_FILE_EXCLUDED_FILENAMES = frozenset({
    "LICENSE", "COPYING", "NOTICE",
    # Dependency lock files: large, machine-generated, no search value.
    "pnpm-lock.yaml",
    "package-lock.json",
    "yarn.lock",
    "bun.lockb",
    "Cargo.lock",
    "poetry.lock",
    "Gemfile.lock",
    "composer.lock",
    "pdm.lock",
    "uv.lock",
})

# 128 KB — enough to index any real source file; prevents lock files,
# minified JS, and generated TypeScript declarations from inflating
# the DB. (Was 1 MB; dropped because 74 MB DB corruption correlated
# with unbounded body storage on large symlinked projects.)
_FILE_MAX_BYTES = 128 * 1024   # 128 KB
_FILE_MAX_LINE_CHARS = 10_000


def _should_index_body(
    path: Path,
    rel_path: str,
    body: str,
    body_config: "BodyConfig | None" = None,
) -> bool:
    """Return True if this file's body should be indexed in scry__file.

    When body_config is provided, also applies body_mode and [scope.body]
    glob filtering on top of the hard-coded extension/segment exclusions.
    """
    # body_mode gate: "off" suppresses all body FTS indexing.
    if body_config is not None and body_config.mode == "off":
        return False

    # Extension exclusion
    if path.suffix.lower() in _FILE_EXCLUDED_EXTENSIONS:
        return False
    # Filename exclusion (exact + prefix match for LICENSE.txt etc.)
    stem = path.stem
    if stem in _FILE_EXCLUDED_FILENAMES or path.name in _FILE_EXCLUDED_FILENAMES:
        return False
    # Path-segment exclusion
    norm = rel_path.replace("\\", "/")
    for seg in _FILE_EXCLUDED_PATH_SEGMENTS:
        if norm.startswith(seg + "/") or f"/{seg}/" in norm:
            return False
    # Size cap ([scope.body_large] raises it for the files it names)
    size = len(body.encode("utf-8", errors="replace"))
    if size > _FILE_MAX_BYTES and not (
        body_config is not None
        and size <= body_config.large_max_kb * 1024
        and _matches_scope_globs(rel_path, body_config.large)
    ):
        return False
    # Long-line heuristic
    if any(len(line) > _FILE_MAX_LINE_CHARS for line in body.splitlines()):
        return False

    # body_mode = "scoped": apply [scope.body] glob filtering.
    if body_config is not None and body_config.mode == "scoped":
        if not _matches_scope_globs(rel_path, body_config.scope):
            return False

    return True


def _body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_SQLITE_FILE_SUFFIXES = (
    ".db", ".sqlite", ".sqlite3",
    ".db-shm", ".db-wal", ".db-journal",
    ".sqlite-shm", ".sqlite-wal", ".sqlite-journal",
    ".sqlite3-shm", ".sqlite3-wal", ".sqlite3-journal",
)


def is_sqlite_file(path: Path) -> bool:
    """True for SQLite database files and their -shm/-wal/-journal sidecars.

    These are never indexed, and never opened: closing ANY file descriptor on
    a SQLite file releases every POSIX lock this process holds on it, so a
    daemon that opens scry's own project.db-shm to sniff for binary content
    drops its own SQLite locks, and the next opener truncates the wal-index
    underneath it (SIGBUS).
    """
    return path.name.lower().endswith(_SQLITE_FILE_SUFFIXES)


def _is_binary(path: Path) -> bool:
    if is_scry_own_db_file(path):
        return True  # never open the live DB / sidecars (drops SQLite locks)
    try:
        with path.open("rb") as f:
            chunk = f.read(BINARY_SNIFF_BYTES)
    except OSError:
        return True
    return b"\x00" in chunk


def _load_gitignore_spec(dirpath: Path) -> "Any | None":
    gi = dirpath / ".gitignore"
    if not gi.is_file():
        return None
    try:
        import pathspec
        return pathspec.PathSpec.from_lines("gitwildmatch", gi.read_text(errors="replace").splitlines())
    except ImportError:
        return None
    except Exception:
        return None


def _load_scryignore_spec(dirpath: Path) -> "Any | None":
    """Load a .scryignore file using the same gitwildmatch syntax as .gitignore."""
    si = dirpath / ".scryignore"
    if not si.is_file():
        return None
    try:
        import pathspec
        return pathspec.PathSpec.from_lines("gitwildmatch", si.read_text(errors="replace").splitlines())
    except ImportError:
        return None
    except Exception:
        return None


def _is_gitignored(path: Path, gitignore_specs: "dict[Path, Any]") -> bool:
    real_path = path.resolve()
    for real_dir, spec in gitignore_specs.items():
        if spec is None:
            continue
        try:
            rel = real_path.relative_to(real_dir)
        except ValueError:
            continue
        if spec.match_file(str(rel)):
            return True
    return False


def _is_scryignored(path: Path, scryignore_specs: "dict[Path, Any]") -> bool:
    """Return True if path matches any .scryignore spec in the ancestor chain."""
    real_path = path.resolve()
    for real_dir, spec in scryignore_specs.items():
        if spec is None:
            continue
        try:
            rel = real_path.relative_to(real_dir)
        except ValueError:
            continue
        if spec.match_file(str(rel)):
            return True
    return False


def _matches_scope_globs(rel_path: str, globs: ScopeGlobs) -> bool:
    """Return True if rel_path is in scope: matches at least one include and no exclude."""
    try:
        import pathspec
    except ImportError:
        return True  # graceful fallback: include everything
    norm = rel_path.replace("\\", "/")
    inc_spec = pathspec.PathSpec.from_lines("gitwildmatch", globs.include)
    if not inc_spec.match_file(norm):
        return False
    if globs.exclude:
        exc_spec = pathspec.PathSpec.from_lines("gitwildmatch", globs.exclude)
        if exc_spec.match_file(norm):
            return False
    return True


def _walk_project(
    root: Path,
    exclude_dirs: "frozenset[str] | None" = None,
    exclude_names: "frozenset[str] | None" = None,
    unlisted: "list[str] | None" = None,
) -> Iterable[Path]:
    """Walk project tree following symlinks, with .gitignore and .scryignore filtering.

    Args:
        root: Project root to walk from.
        exclude_dirs: Optional set of directory paths (relative to *root*,
            without trailing slash) to skip entirely during the walk.  When
            provided, any directory whose apparent path relative to ``root``
            matches or is prefixed by an entry in ``exclude_dirs`` is pruned
            from ``dirnames`` before descent — neither that directory nor any
            of its descendants are yielded.  Intended for the same set as
            ``[watch] exclude_dirs`` in config.toml so the scan and the
            inotify-watch registration use consistent exclusions.  ``None``
            means no extra directory exclusions (fall back to the existing
            ``EXCLUDED_DIRS`` and gitignore filtering).
        exclude_names: Optional bare directory names pruned at any depth, in
            addition to ``EXCLUDED_DIRS`` (``[watch] scan_exclude_subdir_names``).
        unlisted: Optional list that receives the absolute path of every
            directory whose listing failed.
    """
    visited: set[Path] = set()
    gitignore_specs: dict[Path, Any] = {}
    scryignore_specs: dict[Path, Any] = {}

    def _on_error(exc: OSError) -> None:
        if unlisted is not None and exc.filename:
            unlisted.append(str(exc.filename))

    for dirpath, dirnames, filenames in os.walk(
        root, followlinks=True, onerror=_on_error
    ):
        dp = Path(dirpath)
        real = dp.resolve()
        if real in visited:
            dirnames[:] = []
            continue
        visited.add(real)

        # Compute apparent relative path (through symlinks, not resolved).
        # os.walk with followlinks=True uses the original (symlink) path, so
        # dp is always relative to root even when descending into symlinks.
        try:
            rel_dp = str(dp.relative_to(root))
            if rel_dp == ".":
                rel_dp = ""
        except ValueError:
            rel_dp = ""

        # Prune this whole subtree if it matches an excluded dir.
        if exclude_dirs and rel_dp:
            if any(
                rel_dp == e or rel_dp.startswith(e + "/")
                for e in exclude_dirs
            ):
                dirnames[:] = []
                continue

        spec = _load_gitignore_spec(dp)
        if spec is not None:
            gitignore_specs[real] = spec

        scry_spec = _load_scryignore_spec(dp)
        if scry_spec is not None:
            scryignore_specs[real] = scry_spec

        dirnames[:] = [
            d for d in dirnames
            if d not in EXCLUDED_DIRS
            and not (exclude_names and d in exclude_names)
            and not d.startswith(".")
            # Prune dirs whose relative path matches an excluded dir prefix.
            and (
                not exclude_dirs
                or not any(
                    (f"{rel_dp}/{d}" if rel_dp else d) == e
                    or (f"{rel_dp}/{d}" if rel_dp else d).startswith(e + "/")
                    for e in exclude_dirs
                )
            )
            and (
                (dp / d).is_symlink()
                or (
                    not _is_gitignored(dp / d, gitignore_specs)
                    and not _is_scryignored(dp / d, scryignore_specs)
                )
            )
        ]

        for fn in filenames:
            fp = dp / fn
            if (
                not _is_gitignored(fp, gitignore_specs)
                and not _is_scryignored(fp, scryignore_specs)
            ):
                yield fp


def _is_ephemeral(rel_path: str) -> int:
    return 1 if rel_path.endswith(".scratch.md") else 0


def _under_agent(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return norm == "agent" or norm.startswith("agent/")


def _split_ref(ref: str) -> tuple[str, str]:
    """Split 'target_id#fragment' into (target_id, fragment_or_empty).

    Fragment includes the leading '#', e.g. '#FR3'.
    Returns ('target_id', '') for refs without a fragment.
    """
    if "#" in ref:
        idx = ref.index("#")
        return ref[:idx], ref[idx:]
    return ref, ""


# ---------------------------------------------------------------------------
# Relationship sync (scry__rel)
# ---------------------------------------------------------------------------

def _sync_rel_predicate(
    conn: sqlite3.Connection,
    marker_id: str,
    predicate: str,
    targets: list[str],
) -> list[str]:
    """Replace scry__rel rows for (marker_id, predicate) with the given targets.

    Returns warning messages for self-loops and cycles (depends_on only).
    """
    conn.execute(
        "DELETE FROM scry__rel WHERE from_id = ? AND predicate = ?",
        (marker_id, predicate),
    )
    warnings: list[str] = []
    for target in targets:
        if target == marker_id:
            warnings.append(f"self-loop in {predicate} ignored: {marker_id}")
            continue
        if predicate == "depends_on":
            cycle = conn.execute(
                """
                WITH RECURSIVE reachable(node) AS (
                  SELECT to_id FROM scry__rel WHERE from_id = ? AND predicate = 'depends_on'
                  UNION
                  SELECT r2.to_id FROM scry__rel r2
                  JOIN reachable rc ON r2.from_id = rc.node
                  WHERE r2.predicate = 'depends_on'
                )
                SELECT 1 FROM reachable WHERE node = ? LIMIT 1
                """,
                (target, marker_id),
            ).fetchone()
            if cycle is not None:
                warnings.append(
                    f"cycle in depends_on ignored: {marker_id} -> {target} would form a cycle"
                )
                continue
        conn.execute(
            "INSERT OR IGNORE INTO scry__rel(from_id, to_id, predicate, fragment) VALUES (?, ?, ?, '')",
            (marker_id, target, predicate),
        )
    return warnings


def _sync_relationships(conn: sqlite3.Connection, marker: DocMarker) -> list[str]:
    """Sync scry__rel rows for all relationship fields in the marker."""
    warnings = _sync_rel_predicate(conn, marker.id, "depends_on", marker.depends_on)
    _sync_rel_predicate(conn, marker.id, "implements", marker.implements)
    _sync_rel_predicate(conn, marker.id, "supersedes", marker.supersedes)
    _sync_rel_predicate(conn, marker.id, "satisfies", marker.satisfies)
    return warnings


# ---------------------------------------------------------------------------
# Claims: which file owns an id that two files hold
# ---------------------------------------------------------------------------

# A file's header marker is its first entry block, opening within this many
# lines (room for a shebang, a licence note or frontmatter above it).
HEADER_MAX_LINE = 40


def _header_id(docs: "list[DocMarker]") -> str | None:
    """The id of the file's header marker, or None if it has none.

    Every other entry block in the file is embedded: a copy of another
    file's marker (a saved prompt, a bundle, a test fixture) or a later
    block in a file that holds several.
    """
    if docs and docs[0].span[0] <= HEADER_MAX_LINE:
        return docs[0].id
    return None


def _holds_as_header(project_root: Path, rel_path: str, doc_id: str) -> bool:
    """True if the indexable file at ``rel_path`` has ``doc_id`` as its header."""
    docs = _file_docs(project_root / rel_path, project_root)
    return docs is not None and _header_id(docs) == doc_id


# ---------------------------------------------------------------------------
# upsert_doc
# ---------------------------------------------------------------------------

def upsert_doc(
    conn: sqlite3.Connection,
    marker: DocMarker,
    rel_path: str,
    project_root: "Path | None" = None,
    embedded: bool = False,
) -> "str | None":
    """Upsert a doc marker.  Returns the old path when the doc moved to a
    new path (Trigger 2 signal for the link fixer); returns None otherwise.

    ``embedded`` says the marker is not the header of the file at
    ``rel_path``.  Such a claim does not take the id from a live file that
    has it as its header; the duplicate is recorded and nothing else
    changes.  Claims of the same rank go to the file indexed last.
    """
    h = content_hash(marker.raw_body)
    row = conn.execute(
        "SELECT content_hash, current_path, missing_since FROM scry__doc WHERE id = ?",
        (marker.id,),
    ).fetchone()
    ephemeral = _is_ephemeral(rel_path)

    # Unchanged marker at the same path is a no-op, unless the doc is flagged
    # missing: handle_file_deletion also dropped its edges, so the full upsert
    # below must run to clear the flag and re-sync them.
    if (
        row is not None
        and row["content_hash"] == h
        and row["current_path"] == rel_path
        and row["missing_since"] is None
    ):
        return None

    summary = marker.summary or ""
    kind = marker.kind or "internal"
    status = marker.status or "active"
    weight = marker.weight if marker.weight is not None else 0.5
    # Serialize extras to compact JSON-text; NULL when absent so the column
    # stays sparse and JSON1 predicates short-circuit on missing data.
    extras_json = json.dumps(marker.extras, separators=(",", ":")) if marker.extras else None

    path_changed_from: "str | None" = None   # Trigger 2 signal

    if row is None:
        conn.execute(
            """
            INSERT INTO scry__doc(id, kind, summary, rationale, applies, status, weight,
                                  current_path, content_hash, ephemeral, missing_since, extras,
                                  created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                marker.id, kind, summary, marker.rationale, marker.applies,
                status, weight, rel_path, h, ephemeral, extras_json, _now(), _now(),
            ),
        )
    else:
        old_path = row["current_path"]
        if old_path is not None and old_path != rel_path:
            # Distinguish a file move (old file gone) from a true duplicate
            # (both files simultaneously claim the same ID).  Only the latter
            # warrants a warning; a move is a legitimate path change.
            old_still_exists = (
                (project_root / old_path).is_file()
                if project_root is not None
                else False
            )
            keep_owner = (
                old_still_exists
                and embedded
                and row["missing_since"] is None
                and _holds_as_header(project_root, old_path, marker.id)
            )
            if old_still_exists:
                # Two files claim the same scry ID.  Record this so the
                # link-checker can flag links as ambiguous.  Clear any stale
                # record first to avoid accumulating rows.
                conn.execute(
                    "DELETE FROM scry__warning WHERE kind = 'duplicate_id' AND marker_id = ?",
                    (marker.id,),
                )
                conn.execute(
                    """
                    INSERT INTO scry__warning(kind, marker_kind, marker_id, file_path, message)
                    VALUES ('duplicate_id', 'doc', ?, ?, ?)
                    """,
                    (
                        marker.id,
                        rel_path,
                        f"id claimed by multiple files: {old_path} and {rel_path}",
                    ),
                )
                if keep_owner:
                    return None
            else:
                # Genuine move: signal Trigger 2 to the caller.
                path_changed_from = old_path
        conn.execute(
            """
            UPDATE scry__doc SET kind = ?, summary = ?, rationale = ?, applies = ?,
                                 status = ?, weight = ?, current_path = ?, content_hash = ?,
                                 ephemeral = ?, missing_since = NULL, extras = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                kind, summary, marker.rationale, marker.applies,
                status, weight, rel_path, h, ephemeral, extras_json, _now(), marker.id,
            ),
        )

    # Sync tags join table.
    conn.execute("DELETE FROM scry__doc_tag WHERE doc_id = ?", (marker.id,))
    conn.execute("DELETE FROM scry__doc_tag_fts WHERE doc_id = ?", (marker.id,))
    for tag in marker.tags:
        conn.execute(
            "INSERT OR IGNORE INTO scry__doc_tag(doc_id, tag) VALUES (?, ?)",
            (marker.id, tag),
        )
        conn.execute(
            "INSERT INTO scry__doc_tag_fts(tag, doc_id) VALUES (?, ?)",
            (tag, marker.id),
        )

    # Sync seeded_questions join table.
    conn.execute("DELETE FROM scry__doc_seeded_question WHERE doc_id = ?", (marker.id,))
    conn.execute("DELETE FROM scry__doc_seeded_question_fts WHERE doc_id = ?", (marker.id,))
    for ordinal, question in enumerate(marker.seeded_questions):
        conn.execute(
            "INSERT INTO scry__doc_seeded_question(doc_id, ordinal, question) VALUES (?, ?, ?)",
            (marker.id, ordinal, question),
        )
        conn.execute(
            "INSERT INTO scry__doc_seeded_question_fts(question, doc_id) VALUES (?, ?)",
            (question, marker.id),
        )

    # Sync relationships.
    conn.execute(
        "DELETE FROM scry__warning WHERE kind = 'depends_on_cycle' AND marker_id = ?",
        (marker.id,),
    )
    cycle_warnings = _sync_relationships(conn, marker)
    for msg in cycle_warnings:
        conn.execute(
            """
            INSERT INTO scry__warning(kind, marker_kind, marker_id, file_path, message)
            VALUES ('depends_on_cycle', 'doc', ?, ?, ?)
            """,
            (marker.id, rel_path, msg),
        )

    return path_changed_from


# ---------------------------------------------------------------------------
# upsert_anchor
# ---------------------------------------------------------------------------

def upsert_anchor(
    conn: sqlite3.Connection,
    marker: AnchorMarker,
    doc_id: str | None,
    rel_path: str,
) -> None:
    """Upsert an @scry.anchor marker.

    marker.name is the full 'name~hash' anchor identifier, stored as `id`.
    doc_id is the FK to the owning doc (nullable — files without a doc marker
    still get their anchors indexed, just without a FK).
    """
    h = content_hash(marker.raw_body)
    row = conn.execute(
        "SELECT content_hash, doc_id FROM scry__anchor WHERE id = ?", (marker.name,)
    ).fetchone()
    if row is not None and row["content_hash"] == h and row["doc_id"] == doc_id:
        return

    if row is None:
        conn.execute(
            """
            INSERT INTO scry__anchor(id, doc_id, description, content_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (marker.name, doc_id, marker.description, h, _now(), _now()),
        )
    else:
        conn.execute(
            """
            UPDATE scry__anchor SET doc_id = ?, description = ?, content_hash = ?, updated_at = ?
            WHERE id = ?
            """,
            (doc_id, marker.description, h, _now(), marker.name),
        )

    # Sync seeded_questions join table.
    conn.execute("DELETE FROM scry__anchor_seeded_question WHERE anchor_id = ?", (marker.name,))
    for ordinal, question in enumerate(marker.seeded_questions):
        conn.execute(
            "INSERT INTO scry__anchor_seeded_question(anchor_id, ordinal, question) VALUES (?, ?, ?)",
            (marker.name, ordinal, question),
        )


# ---------------------------------------------------------------------------
# upsert_bind
# ---------------------------------------------------------------------------

def upsert_bind(
    conn: sqlite3.Connection,
    marker: BindMarker,
    source_doc_id: str | None,
    rel_path: str,
) -> None:
    """Upsert a @scry.bind marker record.

    Uniqueness key: (source_local_id, target_id, target_fragment).
    Comma-expanded binds share the same source_local_id but have distinct targets.
    """
    target_id, target_fragment = _split_ref(marker.ref)
    h = content_hash(marker.raw_body)
    row = conn.execute(
        """
        SELECT content_hash, source_doc_id FROM scry__bind
        WHERE source_local_id = ? AND target_id = ? AND target_fragment = ?
        """,
        (marker.local_id, target_id, target_fragment),
    ).fetchone()
    if row is not None and row["content_hash"] == h and row["source_doc_id"] == source_doc_id:
        return

    if row is None:
        conn.execute(
            """
            INSERT INTO scry__bind(source_doc_id, source_local_id, target_id, target_fragment,
                                   comment, content_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (source_doc_id, marker.local_id, target_id, target_fragment,
             marker.comment, h, _now(), _now()),
        )
    else:
        conn.execute(
            """
            UPDATE scry__bind SET source_doc_id = ?, comment = ?, content_hash = ?, updated_at = ?
            WHERE source_local_id = ? AND target_id = ? AND target_fragment = ?
            """,
            (source_doc_id, marker.comment, h, _now(),
             marker.local_id, target_id, target_fragment),
        )


def _write_mtime_stub(conn: sqlite3.Connection, abs_path: Path, rel_path: str) -> None:
    """Make *rel_path*'s row hold its mtime and nothing else."""
    try:
        mtime = str(abs_path.stat().st_mtime)
    except OSError:
        return
    conn.execute(
        """
        INSERT INTO scry__file(path, doc_id, body, content_hash, last_modified)
        VALUES (?, NULL, '', '', ?)
        ON CONFLICT(path) DO UPDATE SET
            doc_id = NULL, body = '', content_hash = '',
            last_modified = excluded.last_modified
        WHERE body != '' OR content_hash != '' OR doc_id IS NOT NULL
           OR last_modified != excluded.last_modified
        """,
        (rel_path, mtime),
    )


# ---------------------------------------------------------------------------
# upsert_file
# ---------------------------------------------------------------------------

def upsert_file(
    conn: sqlite3.Connection,
    abs_path: Path,
    project_root: Path,
    first_doc_id: str | None,
    body: str,
    body_config: "BodyConfig | None" = None,
) -> bool:
    """Upsert a file body into scry__file if it passes exclusion checks.

    Returns True if the body was written (new or updated), False if skipped.

    The rules hold here, where the row is written, so every caller (the
    surface walk, the sweep, the watcher) produces the same row.  Without a
    *body_config* the project's config.toml is read.  A file whose body is
    not stored keeps an mtime-only row and loses any text stored earlier; an
    ignored file gets no row, as the walk and the sweep never visit it.
    """
    rel_path = str(abs_path.relative_to(project_root))
    if body_config is None:
        body_config = get_body_config(project_root)
    # Secret and ignored files never get a body, on any caller's path (the
    # watcher does not run the walk's ignore filtering).
    if is_ignored(rel_path, project_root, get_scan_project_dirs(project_root)):
        blank_body(conn, rel_path)
        return False
    if is_secret_path(rel_path) or not _should_index_body(
        abs_path, rel_path, body, body_config
    ):
        _write_mtime_stub(conn, abs_path, rel_path)
        return False

    h = _body_hash(body)
    row = conn.execute(
        "SELECT content_hash, doc_id FROM scry__file WHERE path = ?", (rel_path,)
    ).fetchone()
    if row is not None and row["content_hash"] == h and row["doc_id"] == first_doc_id:
        return False

    # Store the filesystem mtime as a float string so surface()'s mtime-skip
    # optimization can recognize this row on the next scan.  Previously used
    # _now() (a date-string), which float() cannot parse, so mtime_cache would
    # miss the row and re-index the file on every overflow rescan even when the
    # content was unchanged.  abs_path may not be available here, so fall back
    # to _now() if stat fails (e.g., file deleted between read and upsert).
    try:
        now: str = str(abs_path.stat().st_mtime)
    except OSError:
        now = _now()
    if row is None:
        conn.execute(
            """
            INSERT INTO scry__file(path, doc_id, body, content_hash, last_modified)
            VALUES (?, ?, ?, ?, ?)
            """,
            (rel_path, first_doc_id, body, h, now),
        )
    else:
        conn.execute(
            """
            UPDATE scry__file SET doc_id = ?, body = ?, content_hash = ?, last_modified = ?
            WHERE path = ?
            """,
            (first_doc_id, body, h, now, rel_path),
        )
    return True


# ---------------------------------------------------------------------------
# Warning helpers
# ---------------------------------------------------------------------------

def _record_warnings(conn: sqlite3.Connection, parsed: ParseResult, rel_path: str) -> int:
    """Replace prior misplaced_doc warnings for rel_path and emit fresh ones."""
    conn.execute(
        "DELETE FROM scry__warning WHERE file_path = ? AND kind = 'misplaced_doc'",
        (rel_path,),
    )
    in_agent = _under_agent(rel_path)
    n = 0
    if not in_agent:
        for d in parsed.docs:
            conn.execute(
                """
                INSERT INTO scry__warning(kind, marker_kind, marker_id, file_path, message)
                VALUES ('misplaced_doc', 'doc', ?, ?, ?)
                """,
                (d.id, rel_path, f"@scry.entry {d.id!r} found outside agent/. Move to agent/."),
            )
            n += 1
    return n


# ---------------------------------------------------------------------------
# reindex_file
# ---------------------------------------------------------------------------

def reindex_file(
    conn: sqlite3.Connection,
    abs_path: Path,
    project_root: Path,
    _commit: bool = True,
    _body_config: "BodyConfig | None" = None,
    _marker_scopes: "MarkerScopes | None" = None,
    _link_fix_config: "LinkFixConfig | None" = None,
) -> ParseResult:
    """Parse a single file and upsert its markers.

    Associates anchors and binds with the first doc found in the same file
    (or None if the file has no doc marker).  Clears stale anchor/bind rows
    that previously came from this file's docs but no longer appear.

    Args:
        _commit: When True (the default), commit the transaction after
            writing.  Pass False when the caller batches commits itself
            (e.g. surface() with batch_size > 1).  The watcher always
            passes the default to preserve per-file commit latency.
        _body_config: body_mode and [scope.body] to apply to this file's
            body (default: read from project config.toml).
        _marker_scopes: [scope.entry/anchor/bind] to apply — upserts are
            skipped for marker types whose scope excludes this file
            (default: read from project config.toml).
    """
    rel_path = str(abs_path.relative_to(project_root))
    # Never open SQLite files or the live index DB / sidecars: a plain
    # open()+close() drops this process's SQLite locks on the file.
    if is_sqlite_file(abs_path) or is_scry_own_db_file(
        abs_path, scry_data_dir_real(project_root)
    ):
        return ParseResult()
    try:
        if abs_path.stat().st_size > MAX_INDEXABLE_FILE_BYTES:
            return ParseResult()
    except OSError:
        return ParseResult()
    if _is_binary(abs_path):
        return ParseResult()
    try:
        content = abs_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ParseResult()
    parsed = parse_markers(content)

    # Determine which marker types are in scope for this file.  Read from
    # config when the caller passes none (the watcher does not).
    if _marker_scopes is None:
        _marker_scopes = get_marker_scopes(project_root)
    index_entries = _matches_scope_globs(rel_path, _marker_scopes.entry)
    index_anchors = _matches_scope_globs(rel_path, _marker_scopes.anchor)
    index_binds = _matches_scope_globs(rel_path, _marker_scopes.bind)

    # Collect moved-doc IDs for Trigger 2 (link fixer path-change handling).
    moved_doc_ids: list[str] = []
    # Ids in this file whose row points here after the upserts.  Anchors and
    # binds of an id that another file owns are left as that file wrote them.
    owned: set[str] = set()
    if index_entries:
        header_id = _header_id(parsed.docs)
        for d in parsed.docs:
            old_path = upsert_doc(
                conn, d, rel_path, project_root=project_root,
                embedded=d.id != header_id,
            )
            if old_path is not None:
                moved_doc_ids.append(d.id)
        owned = {
            d.id for d in parsed.docs
            if conn.execute(
                "SELECT 1 FROM scry__doc WHERE id = ? AND current_path = ?",
                (d.id, rel_path),
            ).fetchone()
        }
        # The file may no longer hold an id it held before.
        _retire_unlisted_docs(conn, rel_path, {d.id for d in parsed.docs})

    # The first doc in the file owns anchors and binds (when entries are indexed).
    first_doc_id: str | None = (
        parsed.docs[0].id if (parsed.docs and index_entries) else None
    )

    # Index file body (skipped for binary-ish / excluded files).
    upsert_file(
        conn, abs_path, project_root,
        first_doc_id if first_doc_id in owned else None,
        content, _body_config,
    )

    if index_anchors:
        # Clean stale anchors that were previously owned by this file's doc(s).
        current_doc_ids = owned
        seen_anchor_ids = {m.name for m in parsed.anchors}
        if current_doc_ids:
            placeholders = ",".join("?" * len(current_doc_ids))
            existing_anchors = {
                r["id"]
                for r in conn.execute(
                    f"SELECT id FROM scry__anchor WHERE doc_id IN ({placeholders})",
                    tuple(current_doc_ids),
                ).fetchall()
            }
            for stale_id in existing_anchors - seen_anchor_ids:
                conn.execute("DELETE FROM scry__anchor WHERE id = ?", (stale_id,))

        lost_first = first_doc_id is not None and first_doc_id not in owned
        for a in parsed.anchors:
            if lost_first and conn.execute(
                "SELECT 1 FROM scry__anchor WHERE id = ?", (a.name,)
            ).fetchone():
                continue
            upsert_anchor(conn, a, first_doc_id, rel_path)

    if index_binds:
        # Clean stale binds for the source doc.
        seen_bind_keys = {(_split_ref(m.ref)[0], _split_ref(m.ref)[1]) for m in parsed.binds}
        if first_doc_id in owned:
            existing_binds = {
                (r["target_id"], r["target_fragment"])
                for r in conn.execute(
                    "SELECT target_id, target_fragment FROM scry__bind WHERE source_doc_id = ?",
                    (first_doc_id,),
                ).fetchall()
            }
            for stale_tid, stale_frag in existing_binds - seen_bind_keys:
                conn.execute(
                    "DELETE FROM scry__bind WHERE source_doc_id = ? AND target_id = ? AND target_fragment = ?",
                    (first_doc_id, stale_tid, stale_frag),
                )

        for bind in parsed.binds:
            upsert_bind(conn, bind, first_doc_id, rel_path)

    _record_warnings(conn, parsed, rel_path)

    # -----------------------------------------------------------------
    # Link extraction + lint/fix (Trigger 1 from the link-fixer design).
    # Runs only for Markdown files; skipped when link_fix_mode = "off".
    # -----------------------------------------------------------------
    if abs_path.suffix.lower() == ".md":
        lf_cfg = _link_fix_config
        if lf_cfg is None:
            lf_cfg = get_link_fix_config(project_root)
        if lf_cfg.config_error:
            _write_link_fix_config_error(conn, lf_cfg.config_error, project_root)
        if lf_cfg.mode != "off":
            from scry.service.link_extract import extract_links
            from scry.service.link_checker import check_links_for_file, upsert_links
            links = extract_links(content)
            upsert_links(conn, rel_path, links)

            # Auto mode: attempt CAS rewrites for stale links in this file.
            if lf_cfg.mode == "auto":
                from scry.service.link_fixer import (
                    should_auto_fix,
                    compute_new_target,
                    cas_rewrite_links,
                )
                from scry.service.link_checker import _lookup_index_paths, _resolve_target
                if should_auto_fix(rel_path, abs_path, lf_cfg):
                    rewrites: list[tuple] = []
                    for lref in links:
                        index_paths = _lookup_index_paths(conn, lref.target_id)
                        if len(index_paths) != 1:
                            continue    # dangling or ambiguous — never rewrite
                        index_path = index_paths[0]
                        if not (project_root / index_path).is_file():
                            continue
                        resolved = _resolve_target(lref.raw_target, rel_path)
                        if resolved is None or resolved == index_path.replace("\\", "/"):
                            continue    # already correct
                        new_target = compute_new_target(rel_path, index_path)
                        rewrites.append((lref, new_target))
                    if rewrites:
                        # CAS-rewrite; watcher will re-fire for the written file
                        # (Trigger 1 again), and the second pass will find no stale
                        # links — the loop terminates in one iteration.
                        cas_rewrite_links(abs_path, rewrites, conn, rel_path)

            # Lint check: write/clear scry__warning rows.
            check_links_for_file(conn, rel_path, links, project_root)

            # Trigger 2: when this file's doc moved to a new path, check every
            # file that links to it and update their stale_link warnings.
            if moved_doc_ids:
                from scry.service.link_fixer import check_inbound_links_for_moved_doc
                for moved_id in moved_doc_ids:
                    check_inbound_links_for_moved_doc(
                        conn, moved_id, project_root, lf_cfg
                    )
        else:
            # mode = "off": clear any stale link rows and warnings for this file
            conn.execute("DELETE FROM scry__link WHERE source_path = ?", (rel_path,))
            conn.execute(
                "DELETE FROM scry__warning WHERE file_path = ? AND kind IN "
                "('stale_link', 'dangling_link', 'ambiguous_link')",
                (rel_path,),
            )

    if _commit:
        conn.commit()
    return parsed


# ---------------------------------------------------------------------------
# File/subtree deletion handlers
# ---------------------------------------------------------------------------

def _file_docs(abs_path: Path, project_root: Path) -> "list[DocMarker] | None":
    """The entry markers in the file, or None when it is not parseable text.

    Applies the same guards as reindex_file (SQLite files, the live index,
    oversize and binary files are never opened).
    """
    try:
        if is_sqlite_file(abs_path) or is_scry_own_db_file(
            abs_path, scry_data_dir_real(project_root)
        ):
            return None
        if abs_path.stat().st_size > MAX_INDEXABLE_FILE_BYTES or _is_binary(abs_path):
            return None
        content = abs_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_markers(content).docs


def _file_doc_ids(abs_path: Path, project_root: Path) -> "set[str] | None":
    """Entry ids currently in the file, or None when it is not parseable text."""
    docs = _file_docs(abs_path, project_root)
    return None if docs is None else {d.id for d in docs}


def _retire_unlisted_docs(
    conn: sqlite3.Connection, rel_path: str, keep_ids: "set[str]"
) -> list[str]:
    """Flag missing the live docs at ``rel_path`` whose id is not in ``keep_ids``.

    The file still exists but no longer holds these ids (an id was replaced,
    or the entry block was removed).  Mirrors handle_file_deletion for the
    affected docs only: soft-delete the doc row, hard-delete the anchors,
    binds and edges it owned.  Returns the retired ids.
    """
    rows = conn.execute(
        "SELECT id FROM scry__doc WHERE current_path = ? AND missing_since IS NULL",
        (rel_path,),
    ).fetchall()
    stale = [r["id"] for r in rows if r["id"] not in keep_ids]
    if not stale:
        return []
    now = _now()
    for doc_id in stale:
        conn.execute(
            "UPDATE scry__doc SET missing_since = ? WHERE id = ?", (now, doc_id)
        )
        conn.execute("DELETE FROM scry__anchor WHERE doc_id = ?", (doc_id,))
        conn.execute("DELETE FROM scry__bind WHERE source_doc_id = ?", (doc_id,))
        conn.execute("DELETE FROM scry__rel WHERE from_id = ?", (doc_id,))
    return stale


def handle_file_deletion(conn: sqlite3.Connection, rel_path: str) -> None:
    """Soft-delete docs; hard-delete anchors/binds/relationships/file for a removed file."""
    now = _now()
    doc_ids = [
        r["id"] for r in conn.execute(
            "SELECT id FROM scry__doc WHERE current_path = ? AND missing_since IS NULL",
            (rel_path,),
        ).fetchall()
    ]
    conn.execute(
        "UPDATE scry__doc SET missing_since = ? WHERE current_path = ? AND missing_since IS NULL",
        (now, rel_path),
    )
    if doc_ids:
        placeholders = ",".join("?" * len(doc_ids))
        conn.execute(f"DELETE FROM scry__anchor WHERE doc_id IN ({placeholders})", tuple(doc_ids))
        conn.execute(f"DELETE FROM scry__bind WHERE source_doc_id IN ({placeholders})", tuple(doc_ids))
        for doc_id in doc_ids:
            conn.execute("DELETE FROM scry__rel WHERE from_id = ?", (doc_id,))
    conn.execute("DELETE FROM scry__warning WHERE file_path = ?", (rel_path,))
    # Hard-delete the file body row — it's derivable from disk; no value in orphan.
    conn.execute("DELETE FROM scry__file WHERE path = ?", (rel_path,))
    # Hard-delete link rows where this file was the source.
    conn.execute("DELETE FROM scry__link WHERE source_path = ?", (rel_path,))
    conn.commit()


def _file_is_gone(abs_path: str) -> bool:
    """True when *abs_path* is certainly not a file the index can read.

    Decided by ``stat`` of the one path, never by a directory listing: a
    permission or I/O error proves nothing, so the row is kept.  A dangling
    link (a drive that is not mounted) reports ENOENT and counts as gone; the
    next walk reads the file again once the target is back.
    """
    try:
        st = os.stat(abs_path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError as exc:
        return exc.errno == errno.ELOOP
    return not stat.S_ISREG(st.st_mode)


def prune_gone_file_rows(
    conn: sqlite3.Connection, project_root: Path, paths: Iterable[str]
) -> int:
    """Delete the ``scry__file`` rows among *paths* whose file is gone.

    Commits in batches so a large backlog never holds the write lock for
    long.  The DELETE trigger removes the full-text entries.  Docs are not
    touched.  Returns the number of rows removed.
    """
    root_s = str(project_root)
    if not os.path.isdir(root_s):
        return 0
    gone = [(p,) for p in paths if _file_is_gone(os.path.join(root_s, p))]
    for n, start in enumerate(range(0, len(gone), _PRUNE_BATCH), start=1):
        conn.executemany(
            "DELETE FROM scry__file WHERE path = ?", gone[start:start + _PRUNE_BATCH]
        )
        conn.commit()
        if n % _CHECKPOINT_EVERY_BATCHES == 0:
            _passive_checkpoint(conn)
    return len(gone)


def handle_subtree_deletion(conn: sqlite3.Connection, prefix: str) -> None:
    """Soft-delete docs; hard-delete anchors/binds/file-rows for a removed subtree."""
    now = _now()
    doc_ids = [
        r["id"] for r in conn.execute(
            "SELECT id FROM scry__doc WHERE current_path LIKE ?", (prefix + "%",)
        ).fetchall()
    ]
    conn.execute(
        "UPDATE scry__doc SET missing_since = COALESCE(missing_since, ?) WHERE current_path LIKE ?",
        (now, prefix + "%"),
    )
    if doc_ids:
        placeholders = ",".join("?" * len(doc_ids))
        conn.execute(f"DELETE FROM scry__anchor WHERE doc_id IN ({placeholders})", tuple(doc_ids))
        conn.execute(f"DELETE FROM scry__bind WHERE source_doc_id IN ({placeholders})", tuple(doc_ids))
    conn.execute("DELETE FROM scry__warning WHERE file_path LIKE ?", (prefix + "%",))
    conn.execute("DELETE FROM scry__file WHERE path LIKE ?", (prefix + "%",))
    conn.execute("DELETE FROM scry__link WHERE source_path LIKE ?", (prefix + "%",))
    conn.commit()


# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

# Batch commits between WAL checkpoints during a surface walk (20 * 50 files).
_CHECKPOINT_EVERY_BATCHES = 20
_PRUNE_BATCH = 200


def _passive_checkpoint(conn: sqlite3.Connection) -> None:
    """Fold committed WAL frames into the main DB file, best-effort.

    The daemon's catch-up connection runs with ``wal_autocheckpoint=0`` so
    that closing it can never checkpoint+truncate the WAL under the
    daemon's feet.  Without any checkpoint, a long walk writes every batch
    into one ever-growing WAL (350 MB after 2 minutes of cold scan), which
    makes reads and crash recovery slower the longer the scan runs.
    PASSIVE never truncates, never deletes and never blocks readers or
    writers: it only copies frames that no reader still needs, and lets
    the next writer reuse the WAL from the start once it is fully
    checkpointed.  A busy/locked result is fine; the next call retries.
    """
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.Error:
        pass


def _daemon_lock_holder(root: Path) -> str | None:
    """Return a description of the live daemon holding ``daemon.lock``, or None.

    Non-blocking probe: tries LOCK_EX|LOCK_NB on the lock file.  A held lock
    means a daemon owns the index.  Returns ``" (pid N)"`` (pid text may be
    empty) when held, ``None`` when no daemon holds the lock or the lock file
    is absent/unreadable.
    """
    import fcntl as _fcntl
    from scry.daemon.client import get_daemon_lock_path as _get_lock_path

    lock_path = _get_lock_path(root)
    if not lock_path.exists():
        return None
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            _fcntl.flock(fd, _fcntl.LOCK_UN)
            return None
        except BlockingIOError:
            pid_text = ""
            try:
                pid_text = f" (pid {lock_path.read_text().strip()})"
            except OSError:
                pass
            return pid_text or " "
        except OSError:
            return None
    finally:
        os.close(fd)


def surface(
    conn: sqlite3.Connection,
    project_root: Path | None = None,
    force: bool = False,
    path: str | None = None,
    rebuild: bool = False,
    batch_size: int = 50,
    _rebuild_db_path: Path | None = None,
    _body_config: "BodyConfig | None" = None,
    _marker_scopes: "MarkerScopes | None" = None,
    _link_fix_config: "LinkFixConfig | None" = None,
) -> dict[str, Any]:
    """Walk the project (or a scoped path), reindex files, then flag/cleanup missing rows.

    Args:
        conn: Open SQLite connection (live DB). Used as the mtime-cache source
              so Option A mtime-skip is preserved even in rebuild mode.
        project_root: Project root override (defaults to config value).
        force: If True, (a) hard-deletes records whose files no longer exist
               and (b) bypasses the mtime skip — every file is re-indexed
               regardless of whether its mtime has changed since the last
               surface. Use for explicit full rebuilds.
        path: Optional scope — relative to project root.
              None  → full corpus walk (existing behaviour).
              <file> → re-index exactly that one file.
              <dir>  → re-index every file under that directory, recursively.
              Raises ValueError if path does not exist on disk.
        rebuild: When True, build the new DB in a separate ``project.db.new``
                 file (same directory as ``project.db``), then atomically rename
                 it into place. The live ``project.db`` is never locked during
                 the build — the MCP server and watcher continue operating
                 normally. After the rename, a ``project.db.rebuild_flag``
                 sidecar is written so server.py can detect the swap. When
                 False (default), all writes go directly to ``conn``.
                 ``rebuild=True`` and ``force=True`` are composable: build in
                 isolation AND bypass mtime skip.
        batch_size: Number of files to process between commits during the main
                 walk. Higher values reduce fsync overhead on cold walks at the
                 cost of more work lost if the process is killed mid-walk.
                 Set to 1 for per-file commit behaviour (matches the watcher).
                 Defaults to 50, which cuts fsync calls by ~98% on a cold walk.
        _rebuild_db_path: Override the DB path used to place ``project.db.new``.
                          For tests only; production always uses ``get_db_path()``.
        _body_config: Override body config (default: read from project config.toml).
        _marker_scopes: Override marker scopes (default: read from project config.toml).
    """
    root = project_root or get_project_root()

    # Load body/marker/link-fix scope config once for this surface run.
    body_cfg = _body_config if _body_config is not None else get_body_config(root)
    marker_scps = _marker_scopes if _marker_scopes is not None else get_marker_scopes(root)
    lf_cfg = _link_fix_config if _link_fix_config is not None else get_link_fix_config(root)
    # Emit config error once per surface run (not per file)
    if lf_cfg.config_error:
        _write_link_fix_config_error(conn, lf_cfg.config_error, root)
        conn.commit()

    # Validate and resolve scoped path.
    scope_is_file: bool | None = None
    abs_scope: Path | None = None
    if path is not None:
        abs_scope = root / path
        if not abs_scope.exists():
            raise ValueError(f"path does not exist: {path!r}")
        scope_is_file = abs_scope.is_file()

    # --- Rebuild mode setup ---
    # _wconn is the write target throughout; defaults to conn so the non-rebuild
    # path is completely unchanged. In rebuild mode _wconn is a fresh connection
    # to project.db.new; conn is used only for the doc-count guard.
    _wconn: sqlite3.Connection = conn
    _new_db_path: Path | None = None
    _flag_path: Path | None = None
    _db_path: Path | None = None

    if rebuild:
        # Daemon ownership guard: refuse to swap the live index while a daemon
        # process holds daemon.lock.  A one-shot rebuild that swaps in a fresh
        # DB severs the daemon from its index and leaves it writing to an
        # unlinked inode (the exact incident that produced a 6-doc live index).
        _holder = _daemon_lock_holder(root)
        if _holder is not None:
            raise RuntimeError(
                f"scry daemon is running{_holder} and owns the index. "
                "Stop the daemon first (`scry daemon stop`) or route "
                "this rebuild through the daemon (`scry surface`)."
            )

    if rebuild:
        from scry.config import get_db_path as _get_db_path
        from scry.service.migration import run_migrations as _run_migrations

        _db_path = _rebuild_db_path if _rebuild_db_path is not None else _get_db_path()
        _new_db_path = _db_path.parent / (_db_path.name + ".new")
        _flag_path = _db_path.parent / (_db_path.name + ".rebuild_flag")
        # Clean up any stale partial build from a prior failed run.
        if _new_db_path.exists():
            _new_db_path.unlink()
        _new_db_path.parent.mkdir(parents=True, exist_ok=True)
        _wconn = sqlite3.connect(str(_new_db_path), timeout=30)
        _wconn.execute("PRAGMA journal_mode = WAL")
        _wconn.execute("PRAGMA busy_timeout = 30000")
        _wconn.row_factory = sqlite3.Row
        _run_migrations(conn=_wconn)

    _rebuild_ok = False
    try:
        visited_paths: set[str] = set()
        unlisted: list[str] = []
        counts = {"files_scanned": 0, "markers_indexed": 0, "files_skipped": 0}

        # Load scan_exclude_dirs from config to prune external project trees
        # (e.g. agent/projects) that have their own scry daemons and would
        # otherwise add minutes of node_modules/src/dist traversal.
        #
        # NOTE: scan_exclude_dirs is intentionally SEPARATE from watch
        # exclude_dirs.  Watch exclusions (e.g. "agent/runtime/tracks") are
        # about preventing inotify IN_Q_OVERFLOW, not about skipping markers.
        # The periodic rescan must still walk tracks/ so wake reports, lessons,
        # and other @scry.entry markers in that tree stay indexed.
        # get_scan_exclude_dirs() falls back to get_watch_exclude_dirs() when
        # scan_exclude_dirs is not explicitly configured (backward compat).
        _walk_exclude_dirs = get_scan_exclude_dirs(root)

        # Load watch-excluded filenames and also skip them during the scan
        # walk.  These are high-churn operational files (e.g.
        # dispatch-skip-count.txt, status.yaml) that the inotify watcher
        # already ignores.  Walking them during every periodic rescan causes
        # sustained CPU load proportional to the write volume in
        # agent/runtime/tracks without producing any indexable content —
        # they never carry @scry.entry markers.
        _scan_exclude_filenames: frozenset[str] = (
            get_watch_exclude_filenames(root) if root else frozenset()
        )

        if path is None:
            # Full walk: warnings are derived state — wipe and rebuild from scratch.
            _wconn.execute("DELETE FROM scry__warning")
            _scan_names = get_scan_exclude_subdir_names(root)
            _proj_dirs = get_scan_project_dirs(root)
            files_iter: Iterable[Path] = _walk_project(
                root,
                # scan_project_dirs trees are walked child-by-child below.
                exclude_dirs=_walk_exclude_dirs | _proj_dirs,
                exclude_names=_scan_names,
                unlisted=unlisted,
            )
            if _proj_dirs:
                # Each child of a scan_project_dirs entry is its own project
                # root: its own .gitignore applies, the parent's does not, and
                # paths stay under the apparent <dir>/<child>/ prefix.
                import itertools
                files_iter = itertools.chain(
                    files_iter,
                    *(
                        _walk_project(
                            root / c, exclude_names=_scan_names, unlisted=unlisted
                        )
                        for c in project_child_roots(root, _proj_dirs)
                    ),
                )
        elif scope_is_file:
            # Single file: _record_warnings in reindex_file handles per-file cleanup.
            files_iter = [abs_scope]  # type: ignore[assignment]
        else:
            # Directory subtree.
            assert abs_scope is not None
            # For a scoped walk, only apply exclude_dirs if the scope itself is
            # not inside an excluded dir (avoid masking explicit targeted scans).
            try:
                scope_rel = str(abs_scope.relative_to(root))
            except ValueError:
                scope_rel = ""
            _scope_in_excluded = bool(_walk_exclude_dirs) and any(
                scope_rel == e or scope_rel.startswith(e + "/")
                for e in _walk_exclude_dirs
            )
            files_iter = _walk_project(
                abs_scope,
                exclude_dirs=None if _scope_in_excluded else _walk_exclude_dirs,
                unlisted=unlisted,
            )

        # Load mtime cache from _wconn so Option A mtime-skip is preserved
        # for incremental (non-rebuild) updates while ensuring a fresh rebuild
        # re-indexes every file.
        #
        # In non-rebuild mode _wconn IS conn (the live DB), so the cache is
        # populated from prior surface runs and unchanged files are skipped
        # on subsequent calls — the existing behaviour.
        #
        # In rebuild mode _wconn is the brand-new project.db.new (no rows).
        # Loading from _wconn gives an EMPTY cache, so EVERY file is
        # re-indexed into the new DB.  This fixes the "27,956 files skipped /
        # 6 docs indexed" bug where loading from conn (the live DB) caused the
        # rebuild to skip almost everything and produce a near-empty database.
        mtime_cache: dict[str, float] = {}
        if not force:
            try:
                rows = _wconn.execute(
                    "SELECT path, last_modified FROM scry__file"
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for r in rows:
                try:
                    mtime_cache[r["path"]] = float(r["last_modified"])
                except (TypeError, ValueError):
                    # Stored as a date string from an older version — not a valid
                    # float mtime.  Treat as "not known"; file will be re-indexed
                    # and the mtime stored as a float on this run.
                    pass

        _batch_counter = 0  # files processed since last batch commit
        _batches_since_ckpt = 0  # batch commits since last WAL checkpoint
        for fp in files_iter:
            # Skip high-churn operational files that the inotify watcher also
            # ignores (watch.exclude_filenames in config.toml).  These files
            # never carry @scry.entry markers and do not benefit from mtime
            # stubs because the watcher never fires events for them either.
            if _scan_exclude_filenames and fp.name in _scan_exclude_filenames:
                continue

            rel = str(fp.relative_to(root))
            visited_paths.add(rel)
            counts["files_scanned"] += 1

            # Mtime skip: if the file's mtime matches the value stored from the last
            # surface, skip the read + parse + write entirely.  Bypassed when
            # force=True so explicit full rebuilds always re-index every file.
            try:
                current_mtime = os.stat(fp).st_mtime
            except OSError:
                current_mtime = None

            if (
                not force
                and current_mtime is not None
                and mtime_cache.get(rel) == current_mtime
            ):
                counts["files_skipped"] += 1
                continue

            # Batch-commit mode: reindex_file skips its own commit (_commit=False)
            # and the caller commits every batch_size files instead.
            parsed = reindex_file(
                _wconn, fp, root,
                _commit=False,
                _body_config=body_cfg,
                _marker_scopes=marker_scps,
                _link_fix_config=lf_cfg,
            )
            counts["markers_indexed"] += (
                len(parsed.docs) + len(parsed.anchors) + len(parsed.binds)
            )

            # Persist float mtime for body-excluded files (inbox, followup,
            # timestamps, etc.) that upsert_file() skipped.  These files have
            # no scry__file row yet; insert a mtime-only stub so the NEXT
            # surface() can skip them when mtime is unchanged.  For
            # body-indexed files, upsert_file() already stored float mtime;
            # this ON CONFLICT DO UPDATE is a harmless redundant write.
            # Store as str(mtime) — the last_modified column has TEXT affinity;
            # passing a raw Python float lets SQLite convert it to text with
            # reduced precision, breaking the equality check on the next run.
            # str() uses Python's full round-trip repr, so float(str(x)) == x.
            if current_mtime is not None:
                _wconn.execute(
                    """INSERT INTO scry__file(path, doc_id, body, content_hash, last_modified)
                       VALUES (?, NULL, '', '', ?)
                       ON CONFLICT(path) DO UPDATE SET last_modified = excluded.last_modified""",
                    (rel, str(current_mtime)),
                )

            _batch_counter += 1
            if _batch_counter >= batch_size:
                _wconn.commit()
                _batch_counter = 0
                _batches_since_ckpt += 1
                if _batches_since_ckpt >= _CHECKPOINT_EVERY_BATCHES:
                    _batches_since_ckpt = 0
                    _passive_checkpoint(_wconn)

        # Flag any DB record whose current_path is not on disk.
        # When path is set, only consider docs within the scope.
        flagged = []
        if path is None:
            candidate_rows = _wconn.execute(
                "SELECT id, current_path, missing_since FROM scry__doc WHERE current_path IS NOT NULL"
            ).fetchall()
        elif scope_is_file:
            candidate_rows = _wconn.execute(
                "SELECT id, current_path, missing_since FROM scry__doc WHERE current_path = ?",
                (path,),
            ).fetchall()
        else:
            # Directory: match exact path (unlikely) or anything under it.
            candidate_rows = _wconn.execute(
                "SELECT id, current_path, missing_since FROM scry__doc "
                "WHERE current_path = ? OR current_path LIKE ?",
                (path, path + "/%"),
            ).fetchall()

        # Paths on disk whose rows need a look at the file: a row flagged
        # missing (maybe wrongly), or several live rows (maybe one is an id
        # the file no longer holds).  Unchanged files are mtime-skipped, so
        # reindex_file does not see them.
        _live_by_path: dict[str, int] = {}
        for r in candidate_rows:
            if r["current_path"] and r["missing_since"] is None:
                _live_by_path[r["current_path"]] = _live_by_path.get(r["current_path"], 0) + 1
        _flagged_paths = {
            r["current_path"] for r in candidate_rows if r["missing_since"] is not None
        }
        _ids_in_file: dict[str, "set[str] | None"] = {}

        def _ids_for(cp: str) -> "set[str] | None":
            if cp not in _ids_in_file:
                needs = cp in _flagged_paths or _live_by_path.get(cp, 0) > 1
                _ids_in_file[cp] = _file_doc_ids(root / cp, root) if needs else None
            return _ids_in_file[cp]

        for r in candidate_rows:
            cp = r["current_path"]
            if cp and cp not in visited_paths:
                _wconn.execute(
                    "UPDATE scry__doc SET missing_since = COALESCE(missing_since, ?) WHERE id = ?",
                    (_now(), r["id"]),
                )
                flagged.append({"table": "scry__doc", "id": r["id"], "path": cp})
                continue
            if not cp:
                continue
            ids = _ids_for(cp)
            if ids is not None and r["id"] not in ids:
                # The file is on disk but no longer holds this id.
                if r["missing_since"] is None:
                    _retire_unlisted_docs(_wconn, cp, ids)
                    flagged.append({"table": "scry__doc", "id": r["id"], "path": cp})
            elif r["missing_since"] is not None:
                # File is on disk, was walked and holds this id: clear a stale
                # missing flag (set while its tree was scan-excluded; unchanged
                # files are mtime-skipped so reindex_file never clears it).
                _wconn.execute(
                    "UPDATE scry__doc SET missing_since = NULL WHERE id = ?",
                    (r["id"],),
                )

        deleted: list[dict[str, Any]] = []
        if force:
            if path is None:
                force_rows = _wconn.execute(
                    "SELECT id FROM scry__doc WHERE missing_since IS NOT NULL"
                ).fetchall()
            elif scope_is_file:
                force_rows = _wconn.execute(
                    "SELECT id FROM scry__doc WHERE missing_since IS NOT NULL AND current_path = ?",
                    (path,),
                ).fetchall()
            else:
                force_rows = _wconn.execute(
                    "SELECT id FROM scry__doc "
                    "WHERE missing_since IS NOT NULL AND (current_path = ? OR current_path LIKE ?)",
                    (path, path + "/%"),
                ).fetchall()
            for r in force_rows:
                _wconn.execute("DELETE FROM scry__doc WHERE id = ?", (r["id"],))
                deleted.append({"table": "scry__doc", "id": r["id"]})

        # Prune file rows whose source file is gone (every walk, as the
        # watcher's delete does).  A forced walk also drops rows for files it
        # did not visit (now ignored or excluded), except under a directory it
        # could not list.  Docs are only hard-deleted under force, above; rows
        # are pruned independently so marker-off mode is covered too.
        if path is None:
            body_rows = _wconn.execute("SELECT path FROM scry__file").fetchall()
        elif scope_is_file:
            body_rows = _wconn.execute(
                "SELECT path FROM scry__file WHERE path = ?", (path,)
            ).fetchall()
        else:
            body_rows = _wconn.execute(
                "SELECT path FROM scry__file WHERE path = ? OR path LIKE ?",
                (path, path + "/%"),
            ).fetchall()
        unvisited = [r["path"] for r in body_rows if r["path"] not in visited_paths]
        body_pruned = prune_gone_file_rows(_wconn, root, unvisited)
        if force:
            blind = tuple(d.rstrip(os.sep) + os.sep for d in unlisted)
            for p in unvisited:
                if blind and str(root / p).startswith(blind):
                    continue
                body_pruned += _wconn.execute(
                    "DELETE FROM scry__file WHERE path = ?", (p,)
                ).rowcount

        # Body scope cleanup: on a full surface walk, prune scry__file rows
        # that are now out of scope (body_mode changed or scope narrowed).
        # - body_mode = "off": delete ALL scry__file body rows.
        # - body_mode = "scoped": delete rows whose paths no longer match scope.
        # Skipped for path-scoped runs (only full walk guarantees completeness).
        #
        # NOTE: mtime-only stub rows (body='', doc_id=NULL) are preserved in
        # both "off" and "scoped" modes.  Stubs carry no body content — they
        # exist solely so the mtime cache can skip unchanged files on the next
        # rescan, preventing 5-min overflow rescan stalls on large projects.
        # Deleting them forces re-parse of all excluded files every rescan.
        body_scope_pruned = 0
        if path is None and body_cfg.mode != "on":
            all_body_paths = _wconn.execute(
                # Only consider rows with actual body content.  Mtime-only
                # stubs (body='' AND doc_id IS NULL) are never out-of-scope
                # for body pruning — they carry no body — so skip them.
                "SELECT path FROM scry__file WHERE body != '' OR doc_id IS NOT NULL"
            ).fetchall()
            for r in all_body_paths:
                p = r["path"]
                if body_cfg.mode == "off":
                    _wconn.execute("DELETE FROM scry__file WHERE path = ?", (p,))
                    body_scope_pruned += 1
                elif body_cfg.mode == "scoped":
                    # Also check hard-coded exclusions via the full _should_index_body
                    # path check on a fake empty body — this is enough for the
                    # path/segment/ext checks (body content not needed here).
                    abs_p = root / p
                    if not _should_index_body(abs_p, p, "", body_cfg):
                        _wconn.execute("DELETE FROM scry__file WHERE path = ?", (p,))
                        body_scope_pruned += 1

        # Heal indexes written before secret/ignored files were kept out.
        if path is None:
            body_scope_pruned += sum(purge_forbidden_bodies(_wconn, root))

        _wconn.commit()

        warnings = _wconn.execute(
            "SELECT kind, COUNT(*) AS n FROM scry__warning GROUP BY kind"
        ).fetchall()
        warning_counts = {r["kind"]: r["n"] for r in warnings}
        sample = [
            dict(r) for r in _wconn.execute(
                "SELECT kind, marker_id, file_path, message FROM scry__warning LIMIT 10"
            ).fetchall()
        ]

        # Doc-count regression guard (rebuild mode only).
        #
        # A rebuild that produces fewer docs than the predecessor almost always
        # indicates a configuration error or the mtime-cache bug — not a
        # legitimate reduction in the corpus.  Abort before the swap so the
        # live DB is never replaced with a near-empty one.
        #
        # Skipped when force=True (the caller has explicitly asserted they
        # understand the doc count will drop) or when the existing DB is empty
        # or absent (a first-time build has no predecessor to compare against).
        if rebuild and not force:
            try:
                _old_count: int = conn.execute(
                    "SELECT COUNT(*) FROM scry__doc"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                _old_count = 0
            try:
                _new_count: int = _wconn.execute(
                    "SELECT COUNT(*) FROM scry__doc"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                _new_count = 0
            if _old_count > 0 and _new_count < _old_count:
                raise RebuildAbortedError(
                    f"rebuild aborted: new DB has {_new_count} docs "
                    f"but existing DB has {_old_count}; "
                    f"pass --force to override"
                )

        _rebuild_ok = True
        return {
            "scope": path,
            "files_scanned": counts["files_scanned"],
            "files_skipped": counts["files_skipped"],
            "markers_indexed": counts["markers_indexed"],
            "flagged_missing": flagged,
            "force_deleted": deleted,
            "body_pruned": body_pruned,
            "body_scope_pruned": body_scope_pruned,
            "warnings": {"counts": warning_counts, "sample": sample, "hint": "query scry__warning for the full list"},
            "force": force,
            "rebuild": rebuild,
        }
    finally:
        # Rebuild mode cleanup: checkpoint, close _wconn, then atomically swap.
        # Only swaps when the build completed cleanly (_rebuild_ok=True).
        if rebuild and _wconn is not conn:
            assert _new_db_path is not None
            assert _flag_path is not None
            assert _db_path is not None
            # Checkpoint: merge WAL into project.db.new so it is a complete,
            # self-contained file before the rename.
            try:
                _wconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            _wconn.close()
            # Remove any WAL/SHM sidecars of project.db.new.
            for sidecar in (
                _new_db_path.parent / (_new_db_path.name + "-wal"),
                _new_db_path.parent / (_new_db_path.name + "-shm"),
            ):
                if sidecar.exists():
                    try:
                        sidecar.unlink()
                    except OSError:
                        pass
            if _rebuild_ok and _new_db_path.exists():
                # Doc-count swap guard: refuse to replace the live DB with one
                # that has fewer docs unless --force was given.  Catches the
                # class of bugs where the new DB is underpopulated (mtime-skip
                # on empty write-target, parser regression, etc.).
                # _new_db_path is left in place on abort so it can be inspected.
                if not force:
                    _old_count: int = 0
                    _new_count: int = 0
                    try:
                        _old_count = conn.execute(
                            "SELECT COUNT(*) FROM scry__doc"
                        ).fetchone()[0]
                        _nc = sqlite3.connect(str(_new_db_path), timeout=5)
                        _nc.row_factory = sqlite3.Row
                        _new_count = _nc.execute(
                            "SELECT COUNT(*) FROM scry__doc"
                        ).fetchone()[0]
                        _nc.close()
                    except Exception:
                        pass  # counts are best-effort; zero means guard passes
                    if _old_count > 0 and _new_count < _old_count:
                        raise RebuildAbortedError(
                            f"rebuild produced {_new_count} docs but live DB "
                            f"has {_old_count}; refusing swap — the new index "
                            "would be a regression.  Pass --force to override.  "
                            f"New DB preserved at: {_new_db_path}"
                        )

                # Swap-time daemon guard.  The start-of-run guard above can pass
                # and a daemon can still appear during a rebuild that takes many
                # minutes (any MCP client respawns one on demand).  os.replace()
                # swaps only project.db; the project.db-wal / project.db-shm
                # beside it belong to the OLD file and are keyed by path, so a
                # daemon alive at swap time replays the old WAL onto the new DB
                # and keeps writing into the unlinked inode.  Refuse the swap and
                # keep project.db.new for a retry with the daemon stopped.
                _late_holder = _daemon_lock_holder(root)
                if _late_holder is not None:
                    raise RebuildAbortedError(
                        f"a scry daemon{_late_holder} started during the rebuild "
                        "and owns the index; refusing to swap project.db under "
                        "it (its WAL would be replayed onto the new file).  "
                        "Run `scry daemon stop`, then re-run the rebuild or "
                        f"swap by hand.  New DB preserved at: {_new_db_path}"
                    )

                # Preserve old DB as a dated copy before the atomic swap so
                # it can be recovered if the new DB proves problematic.
                # Only when the old DB actually exists (first-time builds
                # have nothing to preserve).
                if _db_path.exists():
                    _ts = datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H-%M-%SZ"
                    )
                    _backup_path = (
                        _db_path.parent
                        / f"{_db_path.name}.rebuild-swap-{_ts}"
                    )
                    try:
                        shutil.copy2(str(_db_path), str(_backup_path))
                    except OSError:
                        pass  # Backup failure must not prevent the swap.

                # Atomic swap: project.db.new → project.db.
                os.replace(str(_new_db_path), str(_db_path))
                # The old DB's WAL/SHM are path-keyed and now sit beside the new
                # file.  Move them aside so no reader replays old frames onto
                # the new DB.  Processes that already hold them keep their
                # inodes; new openers create fresh sidecars.
                _stale_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
                for _sfx in ("-wal", "-shm"):
                    _side = _db_path.parent / (_db_path.name + _sfx)
                    if _side.exists():
                        try:
                            os.replace(
                                str(_side),
                                str(_db_path.parent / f"{_db_path.name}{_sfx}.stale-after-swap-{_stale_ts}"),
                            )
                        except OSError:
                            pass
                # Signal the MCP server that the DB was replaced.
                try:
                    _flag_path.touch()
                except OSError:
                    pass
            else:
                # Build failed or incomplete — clean up the partial file.
                if _new_db_path.exists():
                    try:
                        _new_db_path.unlink()
                    except OSError:
                        pass
