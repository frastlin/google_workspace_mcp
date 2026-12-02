"""
Measure MCP tool schema sizes as a client sees them.

Starts this checkout's server over stdio with a real MCP client session,
calls list_tools, and prints each tool's schema size: characters of
name + description + inputSchema (JSON), and estimated tokens (chars / 4).
Tools are grouped by service using core/tool_tiers.yaml.

Usage (run from the repo root so this checkout's code is imported):

    python scripts/measure_tool_schemas.py                 # --tools sheets
    python scripts/measure_tool_schemas.py --tools sheets drive
    python scripts/measure_tool_schemas.py --all           # every service
    python scripts/measure_tool_schemas.py --json          # machine-readable

Importing core.server and calling server.list_tools() in-process hung on
2026-12-01, so this always goes through a subprocess stdio session.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO_ROOT = Path(__file__).resolve().parent.parent


def tool_size(tool) -> int:
    """Characters of name + description + inputSchema serialized as JSON."""
    return (
        len(tool.name)
        + len(tool.description or "")
        + len(json.dumps(tool.inputSchema or {}))
    )


def service_map() -> dict[str, str]:
    """Map tool name -> service key from core/tool_tiers.yaml (all tiers)."""
    data = yaml.safe_load((REPO_ROOT / "core" / "tool_tiers.yaml").read_text("utf-8"))
    mapping: dict[str, str] = {}
    for service, tiers in (data or {}).items():
        for names in (tiers or {}).values():
            for name in names or []:
                mapping.setdefault(name, service)
    mapping["start_google_auth"] = "auth"  # registered with every service
    return mapping


async def list_server_tools(server_args: list[str], timeout: float = 90.0):
    """Start main.py over stdio with server_args and return list_tools() result."""
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(REPO_ROOT / "main.py"), *server_args],
        cwd=str(REPO_ROOT),
        env=env,
    )

    async def _run():
        with open(os.devnull, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    return result.tools

    return await asyncio.wait_for(_run(), timeout=timeout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--tools",
        nargs="*",
        default=["sheets"],
        help="Services passed through to main.py --tools (default: sheets).",
    )
    parser.add_argument("--all", action="store_true", help="Load every service.")
    parser.add_argument(
        "--tool-tier", choices=["core", "extended", "complete"], default=None
    )
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--json", action="store_true", help="Print JSON instead.")
    args = parser.parse_args()

    server_args: list[str] = []
    if not args.all and args.tools:
        server_args += ["--tools", *args.tools]
    if args.tool_tier:
        server_args += ["--tool-tier", args.tool_tier]

    try:
        tools = asyncio.run(list_server_tools(server_args, args.timeout))
    except asyncio.TimeoutError:
        print(f"Timed out after {args.timeout}s waiting for the server.", file=sys.stderr)
        return 2

    services = service_map()
    rows = sorted(
        ((t.name, services.get(t.name, "other"), tool_size(t)) for t in tools),
        key=lambda r: r[2],
        reverse=True,
    )
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for _, svc, size in rows:
        totals[svc][0] += size
        totals[svc][1] += 1

    if args.json:
        print(
            json.dumps(
                {
                    "tools": [
                        {"name": n, "service": s, "chars": c, "tokens": c // 4}
                        for n, s, c in rows
                    ],
                    "services": {
                        s: {"tools": n, "chars": c, "tokens": c // 4}
                        for s, (c, n) in totals.items()
                    },
                },
                indent=2,
            )
        )
        return 0

    width = max((len(r[0]) for r in rows), default=10)
    print(f"{'tool':<{width}}  {'service':<10} {'chars':>7} {'tokens':>7}")
    for name, svc, size in rows:
        print(f"{name:<{width}}  {svc:<10} {size:>7} {size // 4:>7}")
    print()
    print(f"{'service':<10} {'tools':>5} {'chars':>8} {'tokens':>7}")
    grand = 0
    for svc, (chars, count) in sorted(totals.items(), key=lambda kv: -kv[1][0]):
        grand += chars
        print(f"{svc:<10} {count:>5} {chars:>8} {chars // 4:>7}")
    print(f"{'TOTAL':<10} {len(rows):>5} {grand:>8} {grand // 4:>7}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
