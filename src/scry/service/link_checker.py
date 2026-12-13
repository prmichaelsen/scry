"""Link checker — decision table from the link-fixer design (Section 5).

Two surfaces:

check_links_for_file(conn, source_path, links, project_root)
    Writes scry__warning rows (stale_link, dangling_link, ambiguous_link)
    for the given source file.  Clears prior link warnings first.
    Call inside the same transaction as reindex_file; caller commits.

check_all_links_dry(conn, project_root, paths=None) -> list[LinkFinding]
    Dry-run: returns structured findings without writing to scry__warning.
    Used by `scry links check`.

upsert_links(conn, source_path, links)
    Replace the scry__link rows for source_path with the given list.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import NamedTuple

from scry.service.link_extract import LinkRef, extract_links


# ---------------------------------------------------------------------------
# Data type
# ---------------------------------------------------------------------------

class LinkFinding(NamedTuple):
    kind: str             # "STALE" | "DANGLING" | "AMBIGUOUS"
    source_path: str      # project-root-relative path of the linking file
    line_no: int
    target_id: str        # the scry ID the link points at
    raw_target: str       # href as written in the source
    index_path: str | None  # current_path in scry__doc (None if absent/ambiguous)
    message: str


# ---------------------------------------------------------------------------
# scry__link helpers
# ---------------------------------------------------------------------------

def upsert_links(
    conn: sqlite3.Connection,
    source_path: str,
    links: list[LinkRef],
) -> None:
    """Replace scry__link rows for *source_path* with *links*.

    Atomically: DELETE all rows for the path, then INSERT the new list.
    Call inside a transaction; caller commits.
    """
    conn.execute("DELETE FROM scry__link WHERE source_path = ?", (source_path,))
    from scry.service.surface import _now
    now = _now()
    for lref in links:
        conn.execute(
            """
            INSERT OR REPLACE INTO scry__link
                (source_path, target_id, raw_target, link_text, line_no, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (source_path, lref.target_id, lref.raw_target, lref.text, lref.line_no, now),
        )


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _lookup_index_paths(
    conn: sqlite3.Connection, target_id: str
) -> list[str]:
    """Return current_path(s) for a scry ID that are present and on disk.

    When two files have claimed the same scry ID, scry__doc collapses to
    one row (PRIMARY KEY).  A ``duplicate_id`` warning emitted at index
    time carries the conflict; we append a sentinel so callers see
    ``len(paths) > 1`` and treat the link as ambiguous.
    """
    rows = conn.execute(
        """
        SELECT current_path FROM scry__doc
        WHERE id = ? AND current_path IS NOT NULL AND missing_since IS NULL
        """,
        (target_id,),
    ).fetchall()
    paths = [r["current_path"] for r in rows]

    if paths:
        dup = conn.execute(
            "SELECT 1 FROM scry__warning WHERE kind = 'duplicate_id' AND marker_id = ? LIMIT 1",
            (target_id,),
        ).fetchone()
        if dup:
            paths.append("__duplicate__")

    return paths


def _resolve_target(raw_target: str, source_path: str) -> str | None:
    """Resolve a relative href to a project-root-relative path.

    Returns None when raw_target is absolute, has a URL scheme, or cannot
    be parsed.  Fragment identifiers (#...) are stripped before comparison.
    """
    # Strip fragment
    target = raw_target.split("#")[0]
    # Skip absolute paths or URLs
    if target.startswith("/") or "://" in target or target.startswith("\\"):
        return None
    if not target:
        return None
    try:
        source_dir = str(Path(source_path).parent)
        joined = os.path.normpath(os.path.join(source_dir, target))
        # Normalise to forward slashes; drop leading "./" artefact
        norm = joined.replace("\\", "/")
        if norm.startswith("./"):
            norm = norm[2:]
        return norm
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Watcher surface: writes warnings to scry__warning
# ---------------------------------------------------------------------------

def _clear_link_warnings(conn: sqlite3.Connection, source_path: str) -> None:
    conn.execute(
        """
        DELETE FROM scry__warning
        WHERE file_path = ?
          AND kind IN ('stale_link', 'dangling_link', 'ambiguous_link')
        """,
        (source_path,),
    )


def _write_link_warning(
    conn: sqlite3.Connection,
    kind: str,
    target_id: str,
    source_path: str,
    message: str,
) -> None:
    conn.execute(
        """
        INSERT INTO scry__warning(kind, marker_kind, marker_id, file_path, message)
        VALUES (?, 'link', ?, ?, ?)
        """,
        (kind, target_id, source_path, message),
    )


def check_links_for_file(
    conn: sqlite3.Connection,
    source_path: str,
    links: list[LinkRef],
    project_root: Path,
) -> None:
    """Write scry__warning rows for stale/dangling/ambiguous links.

    Clears prior link warnings for *source_path* before writing fresh ones.
    Runs entirely inside the caller's transaction (no commit here).
    """
    _clear_link_warnings(conn, source_path)
    if not links:
        return

    for lref in links:
        paths = _lookup_index_paths(conn, lref.target_id)

        if len(paths) > 1:
            msg = (
                f"AMBIGUOUS [{lref.target_id}] at line {lref.line_no}: "
                f"{len(paths)} paths in index"
            )
            _write_link_warning(conn, "ambiguous_link", lref.target_id, source_path, msg)
            continue

        if len(paths) == 0:
            msg = f"DANGLING [{lref.target_id}] at line {lref.line_no}"
            _write_link_warning(conn, "dangling_link", lref.target_id, source_path, msg)
            continue

        index_path = paths[0]
        disk_exists = (project_root / index_path).is_file()

        if not disk_exists:
            msg = (
                f"DANGLING [{lref.target_id}] at line {lref.line_no}: "
                f"index path not on disk: {index_path}"
            )
            _write_link_warning(conn, "dangling_link", lref.target_id, source_path, msg)
            continue

        resolved = _resolve_target(lref.raw_target, source_path)
        index_norm = index_path.replace("\\", "/")

        if resolved is not None and resolved != index_norm:
            msg = (
                f"STALE [{lref.target_id}] at line {lref.line_no}: "
                f"was: {lref.raw_target} → now: {index_path}"
            )
            _write_link_warning(conn, "stale_link", lref.target_id, source_path, msg)


# ---------------------------------------------------------------------------
# CLI dry-run surface
# ---------------------------------------------------------------------------

def check_all_links_dry(
    conn: sqlite3.Connection,
    project_root: Path,
    paths: list[str] | None = None,
) -> list[LinkFinding]:
    """Return link findings without writing to the DB.

    *paths*: optional list of project-root-relative file paths to restrict to.
    ``None`` reads every row from ``scry__link`` (the full project).
    """
    findings: list[LinkFinding] = []

    if paths is not None:
        source_links: list[tuple[str, LinkRef]] = []
        for p in paths:
            abs_p = project_root / p
            if not abs_p.is_file():
                continue
            body = abs_p.read_text(encoding="utf-8", errors="replace")
            for lref in extract_links(body):
                source_links.append((p, lref))
    else:
        rows = conn.execute(
            """
            SELECT source_path, target_id, raw_target, link_text, line_no
            FROM scry__link
            ORDER BY source_path, line_no
            """
        ).fetchall()
        source_links = [
            (
                r["source_path"],
                LinkRef(
                    text=r["link_text"],
                    target_id=r["target_id"],
                    raw_target=r["raw_target"],
                    line_no=r["line_no"] or 0,
                    start=0,
                    end=0,
                ),
            )
            for r in rows
        ]

    for source_path, lref in source_links:
        doc_paths = _lookup_index_paths(conn, lref.target_id)

        if len(doc_paths) > 1:
            findings.append(LinkFinding(
                kind="AMBIGUOUS",
                source_path=source_path,
                line_no=lref.line_no,
                target_id=lref.target_id,
                raw_target=lref.raw_target,
                index_path=None,
                message=(
                    f"AMBIGUOUS [{lref.target_id}] "
                    f"({len(doc_paths)} paths in index)"
                ),
            ))
            continue

        if len(doc_paths) == 0:
            findings.append(LinkFinding(
                kind="DANGLING",
                source_path=source_path,
                line_no=lref.line_no,
                target_id=lref.target_id,
                raw_target=lref.raw_target,
                index_path=None,
                message=f"DANGLING [{lref.target_id}]",
            ))
            continue

        index_path = doc_paths[0]
        disk_exists = (project_root / index_path).is_file()

        if not disk_exists:
            findings.append(LinkFinding(
                kind="DANGLING",
                source_path=source_path,
                line_no=lref.line_no,
                target_id=lref.target_id,
                raw_target=lref.raw_target,
                index_path=index_path,
                message=(
                    f"DANGLING [{lref.target_id}]: index path not on disk"
                ),
            ))
            continue

        resolved = _resolve_target(lref.raw_target, source_path)
        index_norm = index_path.replace("\\", "/")

        if resolved is not None and resolved != index_norm:
            findings.append(LinkFinding(
                kind="STALE",
                source_path=source_path,
                line_no=lref.line_no,
                target_id=lref.target_id,
                raw_target=lref.raw_target,
                index_path=index_path,
                message=(
                    f"STALE [{lref.target_id}] → "
                    f"was: {lref.raw_target} → now: {index_path}"
                ),
            ))

    return findings
