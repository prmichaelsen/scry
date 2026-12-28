"""Tool registration."""
from __future__ import annotations

from scry.config import BodyMode, MarkerMode
from scry.tools.scry_sql import scry_sql
from scry.tools.scry_mint import scry_mint
from scry.tools.scry_mint_with_check import scry_mint_with_check
from scry.tools.scry_surface import scry_surface
from scry.tools.scry_sink import scry_sink
from scry.tools.scry_scrub import scry_scrub
from scry.tools.scry_script import scry_script
from scry.tools.scry_grep import scry_grep
from scry.tools.scry_db_health import scry_db_health
from scry.tools.scry_repair_fts import scry_repair_fts
from scry.tools.scry_expand_query import scry_expand_query

_marker_mode: MarkerMode = "inline"


def get_marker_mode() -> MarkerMode:
    return _marker_mode


def register_tools(
    mcp,
    *,
    marker_mode: MarkerMode = "inline",
    body_mode: BodyMode = "on",
) -> None:
    global _marker_mode
    _marker_mode = marker_mode
    if marker_mode == "off":
        # No markers: only file-body search, manual re-scan, health, repair.
        # scry_grep is still registered here — marker_mode=off is the
        # "search-only" mode where grep is the primary tool.
        mcp.tool()(scry_grep)
        mcp.tool()(scry_surface)
        mcp.tool()(scry_db_health)
        mcp.tool()(scry_repair_fts)
        return
    # Claude Code defers MCP tools: a session gets the name only and loads the
    # definition with a ToolSearch call. This _meta flag keeps scry_sql's in
    # the first request. Only scry_sql carries it.
    mcp.tool(meta={"anthropic/alwaysLoad": True})(scry_sql)
    mcp.tool()(scry_mint)
    mcp.tool()(scry_mint_with_check)
    mcp.tool()(scry_surface)
    mcp.tool()(scry_sink)
    mcp.tool()(scry_scrub)
    mcp.tool()(scry_script)
    # scry_grep is omitted when body_mode="off": no body FTS, so grep
    # would always return empty results. Users should use scry_sql instead.
    if body_mode != "off":
        mcp.tool()(scry_grep)
    mcp.tool()(scry_db_health)
    mcp.tool()(scry_repair_fts)
    mcp.tool()(scry_expand_query)
