"""Measure the installed pilot through the official local STDIO client."""

import asyncio
import json
from math import ceil
from statistics import median
import sys
from time import perf_counter

from mcp import Client
from mcp.client.stdio import StdioServerParameters


async def measure(samples: int, repeats: int) -> dict:
    arguments = [
        "-I", "-B", "-m", "knowledge_service.mcp_readonly", "--principal", "benchmark",
        "--allow-project", "alpha", "--samples", str(samples),
    ]
    params = StdioServerParameters(command=sys.executable, args=arguments)
    started = perf_counter()
    result = {"visible_notes": samples + 4, "repeats": repeats}
    async with Client(params, mode="legacy", read_timeout_seconds=6) as client:
        await client.list_tools()
        result["initialize_and_list_ms"] = round(1000 * (perf_counter() - started), 1)
        for tool, args in (
            ("get_note", {"path": "02_projects/Alpha.md"}),
            ("search_notes", {"query": "workshop", "limit": 10}),
            ("get_knowledge_graph", {"note": {"path": "02_projects/Alpha.md"}, "depth": 2}),
        ):
            values = []
            for _ in range(repeats):
                before = perf_counter()
                response = await client.call_tool(tool, args)
                if response.is_error:
                    raise RuntimeError(f"{tool} returned an error")
                values.append(1000 * (perf_counter() - before))
            result[tool] = {"p50_ms": round(median(values), 1),
                            "p95_ms": round(sorted(values)[ceil(.95 * len(values)) - 1], 1)}
    return result


async def main() -> None:
    for samples in (0, 50, 200):
        print(json.dumps(await measure(samples, 12)), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
