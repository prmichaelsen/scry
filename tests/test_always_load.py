# @scry.entry
# id: code.scry-test-always-load~c3af7785
# kind: code
# status: active
# weight: 0.4
# tags: ["topic:mcp", "mcp", "topic:tool-registration", "tool-registration", "topic:tests", "tests"]
# summary: >
#   Test that tools/list marks scry_sql, and no other scry tool, with _meta
#   anthropic/alwaysLoad in every marker and body mode that registers it.
#   Also: alwaysLoad, deferred tool, ToolSearch, register_tools, unit S2.
# rationale: >
#   Keeps a later registration change from deferring scry_sql again, which
#   costs a session one ToolSearch turn before its first query.
# applies: changing register_tools, adding a tool to scry, raising or lowering the mcp floor
# seeded_questions:
#   - "Which scry tool is always loaded?"
#   - "scry_sql alwaysLoad test"
# @scry.entry.end
"""scry_sql is listed with anthropic/alwaysLoad, and no other tool is (unit S2)."""
from __future__ import annotations

import asyncio

import pytest
from mcp.server.fastmcp import FastMCP

from scry.tools import register_tools


def _listed(marker_mode: str, body_mode: str) -> dict:
    """tools/list entries as a client gets them, by tool name."""
    mcp = FastMCP("scry")
    register_tools(mcp, marker_mode=marker_mode, body_mode=body_mode)  # type: ignore[arg-type]
    return {
        tool.name: tool.model_dump(by_alias=True, exclude_none=True)
        for tool in asyncio.run(mcp.list_tools())
    }


@pytest.mark.parametrize("marker_mode", ["inline", "off"])
@pytest.mark.parametrize("body_mode", ["on", "scoped", "off"])
def test_only_scry_sql_is_always_loaded(marker_mode: str, body_mode: str) -> None:
    listed = _listed(marker_mode, body_mode)

    marked = {
        name: entry["_meta"] for name, entry in listed.items() if "_meta" in entry
    }
    expected = (
        {"scry_sql": {"anthropic/alwaysLoad": True}} if "scry_sql" in listed else {}
    )
    assert marked == expected
    assert ("scry_sql" in listed) == (marker_mode != "off")
