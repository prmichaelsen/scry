"""Unit tests for scry.service.link_extract."""
from __future__ import annotations

from scry.service.link_extract import extract_links, LinkRef


# ---------------------------------------------------------------------------
# Basic extraction
# ---------------------------------------------------------------------------

def test_simple_link_extracted():
    body = "[spec.foo~1a2b3c4d](../spec/spec.foo~1a2b3c4d.md)"
    refs = extract_links(body)
    assert len(refs) == 1
    r = refs[0]
    assert r.target_id == "spec.foo~1a2b3c4d"
    assert r.raw_target == "../spec/spec.foo~1a2b3c4d.md"
    assert r.line_no == 1


def test_link_text_with_md_suffix_stripped():
    body = "[spec.foo~1a2b3c4d.md](spec/spec.foo~1a2b3c4d.md)"
    refs = extract_links(body)
    assert len(refs) == 1
    assert refs[0].target_id == "spec.foo~1a2b3c4d"
    assert refs[0].text == "spec.foo~1a2b3c4d.md"


def test_link_text_without_md_suffix():
    body = "[design.auth~abcdef01](design/design.auth~abcdef01.md)"
    refs = extract_links(body)
    assert len(refs) == 1
    assert refs[0].target_id == "design.auth~abcdef01"
    assert refs[0].text == "design.auth~abcdef01"


def test_multiple_links_in_body():
    body = (
        "See [spec.foo~1a2b3c4d](foo.md) and also "
        "[lesson.bar~deadbeef](bar.md).\n"
    )
    refs = extract_links(body)
    assert len(refs) == 2
    assert refs[0].target_id == "spec.foo~1a2b3c4d"
    assert refs[1].target_id == "lesson.bar~deadbeef"


def test_link_line_numbers_correct():
    body = "line 1\nSee [spec.foo~1a2b3c4d](foo.md)\nline 3\n"
    refs = extract_links(body)
    assert len(refs) == 1
    assert refs[0].line_no == 2


def test_hyphenated_kind_in_link():
    body = "[deliverable-plan.foo~abcd1234](foo.md)"
    refs = extract_links(body)
    assert len(refs) == 1
    assert refs[0].target_id == "deliverable-plan.foo~abcd1234"


# ---------------------------------------------------------------------------
# Inert contexts: fenced code blocks
# ---------------------------------------------------------------------------

def test_link_in_fenced_code_block_ignored():
    body = (
        "Normal text\n"
        "```\n"
        "[spec.foo~1a2b3c4d](foo.md)\n"
        "```\n"
        "After fence\n"
    )
    refs = extract_links(body)
    assert refs == []


def test_link_in_tilde_fenced_block_ignored():
    body = (
        "~~~\n"
        "[spec.foo~1a2b3c4d](foo.md)\n"
        "~~~\n"
    )
    refs = extract_links(body)
    assert refs == []


def test_link_outside_fence_extracted_even_with_fence_in_body():
    body = (
        "[spec.foo~1a2b3c4d](foo.md)\n"
        "```\n"
        "[spec.bar~deadbeef](bar.md)\n"
        "```\n"
        "[lesson.baz~00000000](baz.md)\n"
    )
    refs = extract_links(body)
    assert len(refs) == 2
    assert refs[0].target_id == "spec.foo~1a2b3c4d"
    assert refs[1].target_id == "lesson.baz~00000000"


def test_link_in_longer_backtick_fence_ignored():
    body = (
        "````\n"
        "[spec.foo~1a2b3c4d](foo.md)\n"
        "````\n"
    )
    refs = extract_links(body)
    assert refs == []


# ---------------------------------------------------------------------------
# Inert contexts: inline code spans
# ---------------------------------------------------------------------------

def test_link_in_inline_code_ignored():
    body = "Here is `[spec.foo~1a2b3c4d](foo.md)` inline code."
    refs = extract_links(body)
    assert refs == []


def test_link_outside_inline_code_extracted():
    body = "See `code` and [spec.foo~1a2b3c4d](foo.md) for details."
    refs = extract_links(body)
    assert len(refs) == 1
    assert refs[0].target_id == "spec.foo~1a2b3c4d"


# ---------------------------------------------------------------------------
# Non-tracked links (not extracted)
# ---------------------------------------------------------------------------

def test_regular_prose_link_not_extracted():
    body = "[click here](https://example.com)"
    refs = extract_links(body)
    assert refs == []


def test_link_with_non_id_text_not_extracted():
    body = "[some doc](agent/docs/foo.md)"
    refs = extract_links(body)
    assert refs == []


def test_link_text_too_short_not_extracted():
    body = "[foo~1a2b3c4d](foo.md)"  # only one dot-segment, no subname
    refs = extract_links(body)
    assert refs == []


def test_id_with_uppercase_not_extracted():
    body = "[Spec.foo~1a2b3c4d](foo.md)"
    refs = extract_links(body)
    assert refs == []


def test_id_with_wrong_hash_length_not_extracted():
    body = "[spec.foo~1a2b3c](foo.md)"  # only 6 hex chars
    refs = extract_links(body)
    assert refs == []


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

def test_empty_body():
    assert extract_links("") == []


def test_body_with_no_links():
    body = "Just some text without any scry links.\n"
    assert extract_links(body) == []


def test_link_at_start_of_line():
    body = "[spec.foo~1a2b3c4d](foo.md) starts the line."
    refs = extract_links(body)
    assert len(refs) == 1


def test_link_start_end_positions():
    text = "See [spec.foo~1a2b3c4d](foo.md) here."
    refs = extract_links(text)
    assert len(refs) == 1
    r = refs[0]
    assert text[r.start:r.end] == "[spec.foo~1a2b3c4d](foo.md)"
