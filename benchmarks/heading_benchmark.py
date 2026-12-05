"""Measure parser scaling on synthetic Markdown exports with repeated headings."""

import argparse
import json
import platform
from statistics import median
from time import perf_counter_ns

from knowledge_service.links import parse_body
from knowledge_service.yaml_codec import YamlCodec


def measure(count: int, runs: int) -> dict[str, float | int]:
    body = ("# Daily check\n\n" * count).encode("utf-8")
    snapshot = YamlCodec().decode("synthetic-export.md", body)
    times = []
    for _ in range(runs):
        start = perf_counter_ns()
        parsed = parse_body(snapshot)
        elapsed = perf_counter_ns() - start
        if len(parsed.slugs) != count or f"daily-check-{count - 1}" not in parsed.slugs:
            raise RuntimeError("Expected a unique anchor per repeated heading")
        times.append(elapsed / 1_000_000)
    return {"headings": count, "markdown_bytes": len(body), "median_ms": round(median(times), 3)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[200, 600, 1200, 2400])
    parser.add_argument("--runs", type=int, default=7)
    args = parser.parse_args()
    if min(args.sizes) < 2 or args.runs < 1:
        parser.error("Use at least two headings and one run")
    print(json.dumps({
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}",
        "runs": args.runs,
        "results": [measure(count, args.runs) for count in args.sizes],
    }, indent=2))


if __name__ == "__main__":
    main()
