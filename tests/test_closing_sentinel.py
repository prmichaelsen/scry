"""Closing sentinel line strictness — scry-spec v1.3.3 FR1, Tests 35-37.

Covers both paths: ``parse_markers`` (delegated to scry-parse) and
``strip_markers_from_content`` (scry-mcp's own scrub scanner).
"""
from __future__ import annotations

import pytest

from scry.domain.markers import parse_markers, strip_markers_from_content

T35 = (
    "# @scry.bind impl~aabbccdd spec.X~abcd1234#FR1\n"
    "# a note\n"
    "# @scry.bind.end impl~aabbccdd\n"
    "def func(): pass\n"
)
T36 = (
    "# @scry.bind impl~aabbccdd spec.X~abcd1234#FR1\n"
    "# the block ends at @scry.bind.end, written alone on its own line\n"
    "# @scry.bind.end\n"
    "def func(): pass\n"
)
T37_HTML = (
    "<!-- @scry.bind impl~aabbccdd spec.X~abcd1234#FR1\n"
    "a note\n"
    "@scry.bind.end -->\n"
)
T37_C = (
    "/* @scry.bind impl~aabbccdd spec.X~abcd1234#FR1\n"
    "a note\n"
    "@scry.bind.end */\n"
)


# --- strip path (scry-mcp's own scanner) ---------------------------------

def test_strip_t35_trailing_text_does_not_close():
    out = strip_markers_from_content(T35)
    # Single-line bind: only the opening line is removed; the note and the
    # loose ".end" line are ordinary content.
    assert "# a note" in out
    assert "@scry.bind.end impl~aabbccdd" in out
    assert "@scry.bind impl" not in out


def test_strip_t36_prose_mention_does_not_close():
    out = strip_markers_from_content(T36)
    assert out == "def func(): pass\n"


@pytest.mark.parametrize("src", [T37_HTML, T37_C])
def test_strip_t37_host_delimiters_close(src):
    assert strip_markers_from_content(src) == ""


def test_strip_loose_entry_close_does_not_close():
    src = (
        "<!-- @scry.entry\nid: x.y~aabbccdd\n"
        "@scry.entry.end trailing -->\nkeep\n"
    )
    assert strip_markers_from_content(src) == src


# --- parse path (delegated to scry-parse) --------------------------------

@pytest.mark.xfail(strict=True, reason="scry-parse (Python) 1.3.0 closes on loose .end; fix belongs in scry-parse, spec 1.3.3")
def test_parse_t35_no_block_comment():
    r = parse_markers(T35, "f.py")
    assert len(r.binds) == 1
    assert not r.binds[0].comment


@pytest.mark.xfail(strict=True, reason="scry-parse (Python) 1.3.0 closes on loose .end; fix belongs in scry-parse, spec 1.3.3")
def test_parse_t36_prose_mention_does_not_close():
    r = parse_markers(T36, "f.py")
    assert len(r.binds) == 1
    assert "the block ends at @scry.bind.end" in (r.binds[0].comment or "")


@pytest.mark.parametrize("src", [T37_HTML, T37_C])
def test_parse_t37_host_delimiters_close(src):
    r = parse_markers(src, "f.txt")
    assert len(r.binds) == 1
    assert r.binds[0].comment == "a note"
