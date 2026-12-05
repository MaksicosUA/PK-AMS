"""Measure search over temporary Markdown fixtures, without touching an existing Vault."""

import argparse
from math import ceil
import json
from pathlib import Path
import platform
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from knowledge_service.audit import AuditVault
from knowledge_service.config import VaultConfig
from knowledge_service.query_types import Page
from knowledge_service.repository import MarkdownRepository
from knowledge_service.search import SearchFilters, SearchIndex


def _fixture(root: Path, count: int) -> int:
    collection = root / "05_knowledge"
    collection.mkdir(parents=True)
    relevant = 0
    for number in range(count):
        matched = number % 17 == 0
        relevant += int(matched)
        topic = "Сховище search поиск" if matched else "Щоденник notes заметки"
        body = (f"{topic}. Synthesis and review. Українська мова. Проверка результата. "
                f"Example section number {number}. " * 9)
        (collection / f"Note-{number:05d}.md").write_text(
            f'---\nschema_version: "1.0"\nid: "synthetic-{number}"\ntype: knowledge\n'
            f'title: "{topic} {number}"\nstatus: verified\ncreated: "2026-01-01"\nupdated: "2026-01-02"\n'
            'author: ""\nprojects: []\nrelated: []\ntags: [synthetic, reading]\n---\n'
            f"# {topic}\n\n{body}\n",
            encoding="utf-8",
        )
    return relevant


def _p95(values: list[float]) -> float:
    return sorted(values)[ceil(len(values) * 0.95) - 1]


def _measure(count: int, cold_runs: int, hot_runs: int) -> dict:
    with TemporaryDirectory(prefix="pkams-search-benchmark-") as directory:
        obsidian = Path(directory) / "Obsidian"
        vault = obsidian / "KnowLedgeVault"
        match_count = _fixture(vault, count)
        config = VaultConfig(vault, obsidian)
        auditor = AuditVault(MarkdownRepository(config), config.obsidian_prefix)
        prefix = ("сховище SEARCH поиск",)
        filters = SearchFilters(note_type="knowledge", status="verified", tags=("synthetic",))
        page = Page(20)
        cold: list[float] = []
        scan: list[float] = []
        projection: list[float] = []
        index = None
        for _ in range(cold_runs):
            start = perf_counter_ns()
            report = auditor.run()
            scanned = perf_counter_ns()
            index = SearchIndex(report)
            indexed = perf_counter_ns()
            result = index.search(*prefix, filters=filters, page=page)
            finish = perf_counter_ns()
            if report.error_count or result.total != match_count:
                raise RuntimeError("Synthetic search result differs from fixture expectations")
            cold.append((finish - start) / 1_000_000)
            scan.append((scanned - start) / 1_000_000)
            projection.append((indexed - scanned) / 1_000_000)
        if index is None:
            raise ValueError("At least one cold run is required")
        warm: list[float] = []
        for _ in range(hot_runs):
            start = perf_counter_ns()
            result = index.search(*prefix, filters=filters, page=page)
            warm.append((perf_counter_ns() - start) / 1_000_000)
            if result.total != match_count:
                raise RuntimeError("Warm search result differs from fixture expectations")
        return {
            "notes": count, "matched": match_count, "first_page": len(result.results),
            "cold_median_ms": round(median(cold), 3),
            "audit_median_ms": round(median(scan), 3),
            "index_median_ms": round(median(projection), 3),
            "warm_median_ms": round(median(warm), 3), "warm_p95_ms": round(_p95(warm), 3),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 500, 1500])
    parser.add_argument("--cold-runs", type=int, default=3)
    parser.add_argument("--hot-runs", type=int, default=30)
    args = parser.parse_args()
    if min(*args.sizes, args.cold_runs, args.hot_runs) < 1:
        parser.error("Sizes and run counts must be positive")
    print(json.dumps({
        "python": platform.python_version(), "platform": f"{platform.system()} {platform.machine()}",
        "cold_runs": args.cold_runs, "warm_runs": args.hot_runs,
        "results": [_measure(size, args.cold_runs, args.hot_runs) for size in args.sizes],
    }, indent=2))


if __name__ == "__main__":
    main()
