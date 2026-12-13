"""Link extraction from Markdown file bodies.

extract_links(body: str) -> list[LinkRef]

A *tracked link* is an inline Markdown link whose text is a scry entry ID:

    [spec.foo~1a2b3c4d](../spec/spec.foo~1a2b3c4d.md)

The text may optionally end with `.md`; both forms are recognised.

Inert contexts (links here are skipped, same rule as the marker parser):
- Fenced code blocks (`` ``` `` or ``~~~`` delimited)
- Inline backtick code spans

This module is intentionally pure (no I/O, no DB access).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# Full tracked-link pattern:
#   [<id-with-optional-.md>](<raw-target>)
# ID: kind.name~hex8  or  kind.name~hex8.md
#   - kind segment: [a-z][a-z-]*
#   - at least one dot-separated component after the first segment
#   - hex8: exactly 8 lowercase hex digits
_LINK_RE = re.compile(
    r"\[([a-z][a-z-]*(?:\.[a-z][a-z-]*)+~[0-9a-f]{8}(?:\.md)?)\]\(([^)\s]+)\)"
)

# Fenced code block opener: up to 3 leading spaces + 3+ backticks or tildes
_FENCE_OPEN_RE = re.compile(r"^( {0,3})(```+|~~~+)")


# ---------------------------------------------------------------------------
# Data type
# ---------------------------------------------------------------------------

@dataclass
class LinkRef:
    """A tracked Markdown link found in a file body."""

    text: str        # the link text as written (ID, possibly with .md suffix)
    target_id: str   # normalised scry ID (without .md suffix)
    raw_target: str  # the raw href: the `(...)` content
    line_no: int     # 1-indexed line number
    start: int       # character offset in the line (0-indexed)
    end: int         # character offset in the line (0-indexed, exclusive)


# ---------------------------------------------------------------------------
# Inert-line detection (fenced code blocks)
# ---------------------------------------------------------------------------

def _compute_inert_lines(lines: list[str]) -> set[int]:
    """Return 0-indexed line numbers that fall inside fenced code blocks."""
    inert: set[int] = set()
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i].rstrip("\r\n")
        fence_m = _FENCE_OPEN_RE.match(raw)
        if fence_m:
            fence_char = fence_m.group(2)[0]  # '`' or '~'
            fence_min = len(fence_m.group(2))
            close_re = re.compile(
                rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_min},}}\s*$"
            )
            inert.add(i)
            i += 1
            while i < n:
                inert.add(i)
                if close_re.match(lines[i].rstrip("\r\n")):
                    i += 1
                    break
                i += 1
        else:
            i += 1
    return inert


# ---------------------------------------------------------------------------
# Inline code suppression
# ---------------------------------------------------------------------------

def _strip_inline_code(line: str) -> str:
    """Replace inline backtick code spans with spaces, preserving positions.

    Any backtick run of length N is matched by the next run of exactly N
    backticks.  Unclosed runs are left as-is so we don't misidentify the
    surrounding text as an inert context.
    """
    result = list(line)
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            i += 1
            continue
        # Count the opening backtick run
        j = i
        while j < n and line[j] == "`":
            j += 1
        tick_len = j - i
        # Search for the matching close run
        k = j
        found = False
        while k < n:
            if line[k] == "`":
                m = k
                while m < n and line[m] == "`":
                    m += 1
                if m - k == tick_len:
                    for x in range(i, m):
                        result[x] = " "
                    i = m
                    found = True
                    break
                k = m
            else:
                k += 1
        if not found:
            i = j  # unclosed run — skip past it
    return "".join(result)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def extract_links(body: str) -> list[LinkRef]:
    """Extract tracked Markdown links from *body*.

    Returns one ``LinkRef`` per tracked link found outside inert contexts
    (fenced code blocks and inline code spans).  Order matches source order.
    """
    lines = body.splitlines(keepends=True)
    inert = _compute_inert_lines(lines)
    refs: list[LinkRef] = []

    for idx, raw_line in enumerate(lines):
        if idx in inert:
            continue
        # Suppress inline code spans before searching, preserving offsets
        line = _strip_inline_code(raw_line)
        for m in _LINK_RE.finditer(line):
            text = m.group(1)
            raw_target = m.group(2)
            # Normalise: strip .md suffix from text to obtain the bare scry ID
            target_id = text[:-3] if text.endswith(".md") else text
            refs.append(LinkRef(
                text=text,
                target_id=target_id,
                raw_target=raw_target,
                line_no=idx + 1,
                start=m.start(),
                end=m.end(),
            ))

    return refs
