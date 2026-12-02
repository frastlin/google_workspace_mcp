"""
Token budget test for the Sheets tools (SHEETS_COVERAGE_PLAN.md section 2.4).

Builds every Sheets tool's MCP schema in-process and fails if the total
(name + description + inputSchema JSON, in characters) exceeds the budget.

A tool counts as a Sheets tool if either:
- its function is defined in a ``gsheets.*`` module (covers every current and
  future ``gsheets/sheets_*_tools.py`` tool even before it is listed in the
  tier file), or
- its name appears in any tier of the ``sheets:`` section of
  ``core/tool_tiers.yaml`` (covers the spreadsheet comment tools, whose
  functions are generated in ``core/comments.py``).

The size formula matches scripts/measure_tool_schemas.py, which measures the
same thing over a real stdio client session.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.server import server  # noqa: E402
import gsheets.sheets_tools  # noqa: E402,F401  (registers all Sheets tools)

BUDGET_CHARS = 30_000
LIST_TIMEOUT_S = 30


def _tier_sheets_names() -> set[str]:
    data = yaml.safe_load((REPO_ROOT / "core" / "tool_tiers.yaml").read_text("utf-8"))
    names: set[str] = set()
    for tier_names in (data.get("sheets") or {}).values():
        names.update(tier_names or [])
    return names


def _is_sheets_tool(tool, tier_names: set[str]) -> bool:
    module = getattr(getattr(tool, "fn", None), "__module__", "") or ""
    return module.startswith("gsheets.") or tool.name in tier_names


def _schema_chars(mcp_tool) -> int:
    return (
        len(mcp_tool.name)
        + len(mcp_tool.description or "")
        + len(json.dumps(mcp_tool.inputSchema or {}))
    )


def _sheets_tool_sizes() -> dict[str, int]:
    async def _list():
        return await asyncio.wait_for(server.list_tools(), timeout=LIST_TIMEOUT_S)

    try:
        tools = asyncio.run(_list())
    except asyncio.TimeoutError:
        pytest.skip(f"server.list_tools() did not return within {LIST_TIMEOUT_S}s")

    tier_names = _tier_sheets_names()
    sizes = {}
    for tool in tools:
        if _is_sheets_tool(tool, tier_names):
            mcp_tool = tool.to_mcp_tool()
            sizes[mcp_tool.name] = _schema_chars(mcp_tool)
    return sizes


def test_sheets_schema_total_within_budget():
    sizes = _sheets_tool_sizes()
    # Guard against the filter silently matching nothing.
    assert len(sizes) >= 17, f"Only found {len(sizes)} Sheets tools: {sorted(sizes)}"

    total = sum(sizes.values())
    breakdown = "\n".join(
        f"  {name}: {chars} chars"
        for name, chars in sorted(sizes.items(), key=lambda kv: -kv[1])
    )
    assert total <= BUDGET_CHARS, (
        f"Sheets tool schemas total {total} chars (~{total // 4} tokens) across "
        f"{len(sizes)} tools, over the {BUDGET_CHARS}-char budget. Trim docstrings "
        f"(plan section 2.3) before raising the limit.\n{breakdown}"
    )
    # Visible with `pytest -s`.
    print(f"\nSheets schema total: {total} chars (~{total // 4} tokens), {len(sizes)} tools")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([os.path.abspath(__file__), "-s", "-q"]))
