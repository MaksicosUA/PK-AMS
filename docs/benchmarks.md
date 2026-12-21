# Search measurements v0.4.0

Run on 4 December 2026 on Linux x86_64 with CPython 3.12.3. For each size a separate temporary corpus of synthetic YAML 1.0 notes was created. The body held nine repeats of a short multilingual paragraph. The test query combined the words `сховище SEARCH поиск`, type, status and tag filters and a page of up to 20 results. The number of matches was checked against the fixture design on every run.

| Notes | Matches | Cold search, median | Audit, median | Projection, median | Warm search, median | Warm search, p95 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 6 | 329.265 ms | 303.906 ms | 25.093 ms | 0.066 ms | 0.081 ms |
| 500 | 30 | 1,636.986 ms | 1,504.290 ms | 129.203 ms | 0.226 ms | 0.388 ms |
| 1,500 | 89 | 4,835.625 ms | 4,482.893 ms | 352.140 ms | 0.362 ms | 0.562 ms |

The cold measurement covers a new audit, building the projection and the first query in a Python process. Each size had three such runs. The OS cache between runs was left as it was, and process start-up and CLI JSON serialization were not measured. The warm measurement repeated the query 30 times on the last built projection. p95 is the 95th percentile by the nearest-rank method.

Reading and auditing took most of the cold query time. Repeated queries on one snapshot were much faster. The synthetic corpus has a predictable vocabulary and does not model large attachments, a dense graph or files changing during the read.

## Reproducing

From the project directory, after installing the package:

```bash
.venv/bin/python benchmarks/query_benchmark.py --sizes 100 500 1500 --cold-runs 3 --hot-runs 30
```

The script creates only temporary synthetic directories.

## Repeated measurements for v0.4.1

On 4 December 2026, v0.4.0 and v0.4.1 were run one after the other in the same existing CPython 3.12.3 environment on Linux x86_64 with markdown-it-py 4.3.0. Each version repeated 3 cold and 30 warm queries per corpus size. CLI response time, JSON and starting a new process were not measured separately. The number of matches is the same in both versions.

| Notes | Matches | Cold median v0.4.0 | Cold median v0.4.1 | Audit v0.4.1 | Warm median v0.4.1 | Warm p95 v0.4.1 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 6 | 296.059 ms | 329.050 ms | 306.476 ms | 0.071 ms | 0.090 ms |
| 500 | 30 | 1,451.691 ms | 1,532.771 ms | 1,405.241 ms | 0.218 ms | 0.316 ms |
| 1,500 | 89 | 4,482.371 ms | 4,568.435 ms | 4,210.091 ms | 0.356 ms | 0.430 ms |

In this short measurement the cold search medians of v0.4.1 were 2–11% higher. Total time is mostly reading and auditing. A sequential local measurement does not establish the cause of the difference and does not model the load of a server process.

### Parsing repeated Markdown headings

The synthetic document held repeated sections with the same heading. For each size, the median of seven `parse_body()` calls after decoding the document was measured. Every run checked that the expected number of unique Markdown anchors was created.

| Headings | Size | v0.4.0 | v0.4.1 |
| ---: | ---: | ---: | ---: |
| 200 | 3,000 bytes | 4.928 ms | 2.463 ms |
| 600 | 9,000 bytes | 29.010 ms | 7.582 ms |
| 1,200 | 18,000 bytes | 103.179 ms | 14.978 ms |
| 2,400 | 36,000 bytes | 370.522 ms | 31.358 ms |

With 2,400 headings, parsing became 11.8 times faster. Doubling from 1,200 to 2,400 headings took about 2.09 times as long in v0.4.1. A separate regression test checks the number of lookups in the set of taken names and anchor compatibility with explicit numeric suffixes.

```bash
.venv/bin/python benchmarks/heading_benchmark.py --sizes 200 600 1200 2400 --runs 7
```
