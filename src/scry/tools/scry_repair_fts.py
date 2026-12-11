"""scry_repair_fts MCP tool — rebuild FTS tables from source content."""
from __future__ import annotations

from scry.tools._common import serialize


async def scry_repair_fts() -> str:
    """Rebuild all scry FTS (full-text search) tables from their source
    content tables.

    Use this when ``scry_sql`` or ``scry_grep`` returns unexpected errors
    mentioning FTS vtable corruption, or when ``scry_db_health`` reports
    ``fts_probe: "failed"``.

    Runs PRAGMA integrity_check first. If the main tables (scry__doc,
    scry__anchor, etc.) are corrupt, the command returns ok=false with an
    error — run ``scry surface --rebuild`` instead to restore the whole
    database.

    Returns JSON with:

      ok       true if all FTS tables rebuilt successfully
      error    explanation when ok=false; null otherwise
      rebuilt  list of table names that were rebuilt
    """
    from scry.service.repair import repair_fts

    result = repair_fts()
    return serialize(result)
