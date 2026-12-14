"""Link auto-fixer: compare-and-swap rewrites for stale tracked Markdown links.

Implements the CAS write pattern from the link-fixer design (Section 7b).

Surfaces:

    should_auto_fix(rel_path, abs_path, lf_cfg) -> bool
        Return True when this file is eligible for watcher auto-fix.

    compute_new_target(source_rel, index_rel) -> str
        Relative-path target from source to index path.

    cas_rewrite_links(abs_path, rewrites, conn, source_rel) -> list[RewriteRecord]
        CAS-rewrite stale links in one file.  Returns what was changed.

    check_inbound_links_for_moved_doc(conn, moved_id, project_root, lf_cfg)
        Trigger 2: moved doc -> check/fix every file that links to it.

    fix_links(conn, project_root, paths=None) -> FixResult
        CLI surface: apply stale-link rewrites on demand (no auto-mode
        exclusions; the caller decided to run this explicitly).
"""
from __future__ import annotations

import hashlib
import os
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from scry.config import LinkFixConfig


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

class RewriteRecord(NamedTuple):
    """One successful CAS-rewrite of a stale link target."""
    source_path: str    # project-root-relative path of the rewritten file
    line_no: int
    target_id: str      # the scry ID whose link was fixed
    old_target: str     # href as it was before
    new_target: str     # href as it is now


@dataclass
class FixResult:
    """Aggregate result of a fix_links call."""
    fixed: int = 0                              # successful rewrites
    skipped_hash_mismatch: int = 0              # CAS: file changed between read and replace
    skipped_dangling: int = 0                   # dangling links: never rewritten
    skipped_ambiguous: int = 0                  # ambiguous links: never rewritten
    rewrites: list[RewriteRecord] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Exclusion logic (auto mode only)
# ---------------------------------------------------------------------------

_ALWAYS_EXCLUDED_GLOBS = [
    "**/reports/**",
    "**/.instances/**",
]


def _is_in_git_worktree(abs_path: Path) -> bool:
    """Return True if abs_path is inside a git worktree (not the main checkout).

    A worktree root has a ``.git`` **file** (not directory).  Walking up
    from the file, if we encounter a ``.git`` file before a ``.git``
    directory, the path is in a worktree.
    """
    p = abs_path.parent
    while p != p.parent:
        git = p / ".git"
        if git.is_file():    # worktree: .git is a file
            return True
        if git.is_dir():     # main repo: .git is a directory
            return False
        p = p.parent
    return False


def should_auto_fix(
    rel_path: str,
    abs_path: Path,
    lf_cfg: LinkFixConfig,
) -> bool:
    """Return True when this file is eligible for watcher auto-fix writes.

    Rules:
    - mode must be "auto"
    - not in always-excluded paths (**/reports/**, **/.instances/**)
    - not in a git worktree
    - passes [scope.link_fix] globs (when configured)
    """
    if lf_cfg.mode != "auto":
        return False

    # Always-excluded patterns
    try:
        import pathspec
        excl_spec = pathspec.PathSpec.from_lines(
            "gitwildmatch", _ALWAYS_EXCLUDED_GLOBS
        )
        if excl_spec.match_file(rel_path.replace("\\", "/")):
            return False
    except ImportError:
        pass

    # Git worktree check
    if _is_in_git_worktree(abs_path):
        return False

    # Scope globs from config
    from scry.service.surface import _matches_scope_globs
    if not _matches_scope_globs(rel_path, lf_cfg.scope):
        return False

    return True


# ---------------------------------------------------------------------------
# Target computation
# ---------------------------------------------------------------------------

def compute_new_target(source_rel_path: str, index_rel_path: str) -> str:
    """Compute a new relative link target from source to index path.

    Both paths are project-root-relative (forward slashes).  Returns a
    forward-slash relative path suitable for a Markdown link href.
    """
    source_dir = os.path.dirname(source_rel_path.replace("\\", "/"))
    new_target = os.path.relpath(
        index_rel_path.replace("\\", "/"),
        source_dir or ".",
    ).replace("\\", "/")
    return new_target


# ---------------------------------------------------------------------------
# CAS write
# ---------------------------------------------------------------------------

def cas_rewrite_links(
    abs_path: Path,
    rewrites: "list[tuple]",   # list of (LinkRef, new_target_str)
    conn: "sqlite3.Connection",
    source_rel_path: str,
) -> list[RewriteRecord]:
    """CAS-rewrite stale links in one file.

    *rewrites* is a list of ``(LinkRef, new_target_str)`` pairs.
    Returns RewriteRecord entries for each link that was successfully
    rewritten.  Returns an empty list on hash-mismatch or IO error.

    Side effect: writes one ``link_rewritten`` row to ``scry__warning``
    per successful rewrite (via *conn*; caller must commit).
    """
    if not rewrites:
        return []

    # Resolve symlinks so os.replace works on the real file, not the link.
    real_path = abs_path.resolve()

    # --- Step 1: Read original ---
    try:
        original_bytes = real_path.read_bytes()
    except OSError:
        return []
    original_hash = hashlib.sha256(original_bytes).digest()

    # Decode for text manipulation
    original_text = original_bytes.decode("utf-8", errors="replace")
    lines = original_text.splitlines(keepends=True)

    # --- Step 2: Apply rewrites line by line ---
    # Sort descending by (line_no, start) so char offsets within a line
    # don't shift when multiple rewrites hit the same line.
    rewrites_sorted = sorted(rewrites, key=lambda x: (x[0].line_no, x[0].start), reverse=True)

    applied: list[tuple] = []   # (lref, new_target) for successful replacements
    for lref, new_target in rewrites_sorted:
        line_idx = lref.line_no - 1
        if line_idx < 0 or line_idx >= len(lines):
            continue
        line = lines[line_idx]

        # Href spans inside the parentheses of [text](href).
        # Pattern: [ text ]( href )
        #           ^ lref.start
        #                     ^ href_start
        #                               ^ href_end = lref.end - 1
        href_start = lref.start + 1 + len(lref.text) + 2
        href_end = lref.end - 1

        if href_start < 0 or href_end > len(line) or href_start >= href_end:
            continue

        # Verify content still matches what link_extract saw
        actual_href = line[href_start:href_end]
        if actual_href != lref.raw_target:
            continue   # file changed since extraction; skip this link

        lines[line_idx] = line[:href_start] + new_target + line[href_end:]
        applied.append((lref, new_target))

    if not applied:
        return []

    new_text = "".join(lines)
    new_bytes = new_text.encode("utf-8", errors="replace")

    # --- Step 3: Write temp file in SAME directory (same-fs rename) ---
    tmp_path = real_path.parent / f".scry-link-fix-{uuid.uuid4().hex[:8]}"
    try:
        tmp_path.write_bytes(new_bytes)
    except OSError:
        return []

    # --- Step 4: Re-hash to detect concurrent edits ---
    try:
        current_hash = hashlib.sha256(real_path.read_bytes()).digest()
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return []

    if current_hash != original_hash:
        # File was modified between our read and now — abandon
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return []

    # --- Step 5: Preserve file mode ---
    try:
        file_mode = stat.S_IMODE(real_path.stat().st_mode)
    except OSError:
        file_mode = None

    # --- Step 6: Atomic replace ---
    try:
        os.replace(tmp_path, real_path)
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return []

    if file_mode is not None:
        try:
            real_path.chmod(file_mode)
        except OSError:
            pass

    # --- Step 7: Record rewrites in scry__warning ---
    records: list[RewriteRecord] = []
    for lref, new_target in applied:
        record = RewriteRecord(
            source_path=source_rel_path,
            line_no=lref.line_no,
            target_id=lref.target_id,
            old_target=lref.raw_target,
            new_target=new_target,
        )
        records.append(record)
        conn.execute(
            """
            INSERT INTO scry__warning(kind, marker_kind, marker_id, file_path, message)
            VALUES ('link_rewritten', 'link', ?, ?, ?)
            """,
            (
                lref.target_id,
                source_rel_path,
                (
                    f"auto-fixed: [{lref.target_id}]({lref.raw_target})"
                    f" → ({new_target}) at line {lref.line_no}"
                ),
            ),
        )

    return records


# ---------------------------------------------------------------------------
# Trigger 2: check inbound links for a moved doc
# ---------------------------------------------------------------------------

def check_inbound_links_for_moved_doc(
    conn: "sqlite3.Connection",
    moved_id: str,
    project_root: Path,
    lf_cfg: LinkFixConfig,
) -> None:
    """Trigger 2: moved doc -> check/fix every file that links to it.

    Queries ``scry__link WHERE target_id = moved_id`` and re-runs
    ``check_links_for_file`` on each linking file.  In auto mode, also
    attempts CAS rewrites via ``cas_rewrite_links``.

    Called from ``reindex_file`` after ``upsert_doc`` detects a path
    change.  Runs inside the same connection/transaction as the caller.
    """
    from scry.service.link_checker import (
        _lookup_index_paths,
        _resolve_target,
        check_links_for_file,
    )
    from scry.service.link_extract import extract_links

    rows = conn.execute(
        "SELECT DISTINCT source_path FROM scry__link WHERE target_id = ?",
        (moved_id,),
    ).fetchall()

    for row in rows:
        source_rel = row["source_path"]
        source_abs = project_root / source_rel
        if not source_abs.is_file():
            continue

        try:
            content = source_abs.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        links = extract_links(content)

        # In auto mode, attempt to rewrite stale links pointing at the moved ID.
        if lf_cfg.mode == "auto" and should_auto_fix(source_rel, source_abs, lf_cfg):
            rewrites: list[tuple] = []
            for lref in links:
                if lref.target_id != moved_id:
                    continue
                index_paths = _lookup_index_paths(conn, lref.target_id)
                if len(index_paths) != 1:
                    continue    # dangling or ambiguous — never rewrite
                index_path = index_paths[0]
                if not (project_root / index_path).is_file():
                    continue
                resolved = _resolve_target(lref.raw_target, source_rel)
                index_norm = index_path.replace("\\", "/")
                if resolved is None or resolved == index_norm:
                    continue    # already correct
                new_target = compute_new_target(source_rel, index_path)
                rewrites.append((lref, new_target))

            if rewrites:
                cas_rewrite_links(source_abs, rewrites, conn, source_rel)
                # Re-read for the subsequent lint check so warnings reflect
                # the rewritten content (the watcher will fire another pass,
                # but reading here keeps the DB consistent sooner).
                try:
                    content = source_abs.read_text(encoding="utf-8", errors="replace")
                    links = extract_links(content)
                except OSError:
                    pass

        # Lint check: write/clear scry__warning rows for this source file.
        check_links_for_file(conn, source_rel, links, project_root)


# ---------------------------------------------------------------------------
# CLI surface: fix_links
# ---------------------------------------------------------------------------

def fix_links(
    conn: "sqlite3.Connection",
    project_root: Path,
    paths: "list[str] | None" = None,
) -> FixResult:
    """Apply stale-link CAS rewrites on demand.

    Unlike the auto-mode watcher, ``fix_links`` has no scope exclusions:
    the caller (a person or agent) explicitly chose which paths to fix.
    Dangling and ambiguous links are skipped (never rewritten).

    *paths*: optional list of project-root-relative file paths.
    ``None`` reads every file that has tracked links in ``scry__link``.

    Returns a ``FixResult`` with counts and ``RewriteRecord`` entries.
    Does NOT write ``link_rewritten`` warning rows — it is the caller's
    responsibility if audit-logging is desired.
    """
    from scry.service.link_checker import _lookup_index_paths, _resolve_target
    from scry.service.link_extract import extract_links

    result = FixResult()

    # Build the list of (source_rel_path, [LinkRef]) to check.
    if paths is not None:
        source_links: list[tuple[str, list]] = []
        for p in paths:
            abs_p = project_root / p
            if not abs_p.is_file():
                continue
            try:
                body = abs_p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            source_links.append((p, extract_links(body)))
    else:
        rows = conn.execute(
            "SELECT DISTINCT source_path FROM scry__link ORDER BY source_path"
        ).fetchall()
        source_links = []
        for row in rows:
            sp = row["source_path"]
            abs_p = project_root / sp
            if not abs_p.is_file():
                continue
            try:
                body = abs_p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            source_links.append((sp, extract_links(body)))

    for source_rel, links in source_links:
        source_abs = project_root / source_rel
        rewrites: list[tuple] = []

        for lref in links:
            index_paths = _lookup_index_paths(conn, lref.target_id)

            if len(index_paths) > 1:
                result.skipped_ambiguous += 1
                continue
            if len(index_paths) == 0:
                result.skipped_dangling += 1
                continue

            index_path = index_paths[0]
            if not (project_root / index_path).is_file():
                result.skipped_dangling += 1
                continue

            resolved = _resolve_target(lref.raw_target, source_rel)
            index_norm = index_path.replace("\\", "/")
            if resolved is None or resolved == index_norm:
                continue    # link is correct or unresolvable

            new_target = compute_new_target(source_rel, index_path)
            rewrites.append((lref, new_target))

        if rewrites:
            records = cas_rewrite_links(source_abs, rewrites, conn, source_rel)
            if records:
                result.fixed += len(records)
                result.rewrites.extend(records)
            else:
                # CAS refused (hash mismatch or IO error)
                result.skipped_hash_mismatch += len(rewrites)

    return result
