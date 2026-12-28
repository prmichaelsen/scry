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
