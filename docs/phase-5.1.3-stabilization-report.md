# Phase 5.1.3 · MCP Reliability & Hardening

**5 December 2026 · `0.4.3.dev3` · `feature/mcp-readonly`.**

The independent review archive holds 14 original scripts and the reviewer's complete material about PK & AMS. The scripts were checked by SHA-256. One sentence about an unrelated project was removed from the final message. The archive and the independent conclusion are kept outside Git and outside this repository.

## Fixes and evidence

| Defect | Change | Check |
| --- | --- | --- |
| F01 · SIGINT | The signal handler ends STDIO reading through the EOF path of the MCP SDK. The FIFO is closed, and the supervisor terminates the worker and collects its exit status. | SIGINT when idle and during active work with a queue. Code 0, only two fixed messages, the child PID is gone. |
| F02 · Concurrency | One worker slot and four FIFO positions. The deadline includes waiting. The slot stays taken until the worker is cleaned up, even after a `timeout` answer. | Over STDIO, five of six calls ran in order and the sixth got `busy`. An expired deadline, a protocol cancel and a late `Popen` were checked separately. |
| F03 · Rate limiting | The first 32 frames per sliding second go to the SDK. The next 8 may get a fixed JSON-RPC `1001`. Messages without an ID get no answer. The 41st frame or 32 unfinished requests are grounds for closing. | Checked: correlation by ID, recovery after a pause, the hard limit, an independent limit on unfinished requests, freeing room after a cancel, and rejecting a repeated unfinished ID. |
| F04 · Worker stderr | The read transport drains and discards stderr in chunks. Landlock is inherited from the server. | With `PYTHONVERBOSE=1`, a worker that also wrote more than 300 KiB to stderr returned a successful answer. A synthetic marker did not appear in the server's stdout or stderr. |
| F05 · Protocol diagnostics | A closing reason from a fixed list goes to stderr. The SDK and the rate limiter share one writer with a 2 s wait limit. | Checked: a damaged or oversized frame, an invalid ID, overload, EOF, SIGINT and a blocked output. No dynamic error data appeared in the diagnostics. |
| F06 · Schema consistency | The POSIX selector limits, the status enum, tag limits and the expressible part of the query rules are published. | Schemas were taken from the SDK through `tools/list` and compared with Draft 2020-12 and Pydantic. Allowed filters and sanitized errors were checked over STDIO. Six different regular expressions from the schemas compiled in ECMAScript with the Unicode flag. |

A short control run on the actual `dev2` reproduced all six mismatches. During implementation a race in SDK shutdown on a direct cancel of the main task was also found. Switching to the regular EOF path removed it and kept control over worker clean-up.

## Build check

| Check | Result |
| --- | --- |
| Source tree | **148/148** in 76.078 s. |
| Installed wheel | **148/148** in 108.661 s. An isolated environment with the MCP extra, without `PYTHONPATH`. Offline build and `uv pip check` passed. |
| Earlier tests | All 135 passed from both sources. The 18 earlier files of the test directory are kept byte for byte. |
| New regressions | 13 tests in `tests/test_mcp_reliability.py`. |
| F51-01 | A repeated discovery in the same process after the typed `-32022` error passed. |
| F51-02 | A synchronous 250 ms `Popen` delay, a 20 ms budget, an answer in 22.2 ms. Six late PIDs were cleaned up. Protocol cancels and EOF left no child processes. |
| F51-03 | All 50 original selector forms matched. All six schemas and the SDK calls rejected a UUID with a trailing LF in the same way. |
| Core and Git | All 19 core modules are byte-identical to `v0.4.2`. `HEAD` and the tag commit are `e02226bf8c38435c5468516b794f1f593a869f1f`. The annotated tag object is `45e41a5c311544422d15bd8de869ebaa7107f0e8`. The `.git` files were checked by SHA-256. |
| Wheel SHA-256 | `aa73d575ad0ef830b2d765b79db5802089a0c152690e8d43b5817a4596579ddb`. The 28 Python modules of the package were compared byte for byte. |

The sequential runs were done on Linux with Python 3.12.3, MCP SDK 2.3.0 and Landlock ABI 4. All control runs were limited to CPUs 0 and 1, nice 10 and timeouts of 45–210 s depending on the check. The launcher checked the one-minute host load every two seconds and was to stop the process group after three readings of 10.20 or more. The threshold was computed for 12 available logical cores.

## Benchmark

Installed wheel, local STDIO through the SDK, 12 sequential calls of each tool per set. Values in milliseconds. This measures the sequential scenario; the queue and concurrency were checked separately.

| Visible notes | Initialize and tools/list | Read p50/p95 | Search p50/p95 | Graph p50/p95 |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 1232.5 | 487.3 / 552.4 | 475.6 / 508.7 | 495.1 / 583.2 |
| 54 | 1195.4 | 582.5 / 702.0 | 688.7 / 976.9 | 681.7 / 926.4 |
| 204 | 1557.0 | 917.2 / 1015.4 | 922.3 / 948.5 | 922.3 / 972.1 |

## Limits

- The application budget covers the FIFO and execution; STDIO delivery has a separate budget. After EOF or SIGINT, cleaning up the child process depends on `Popen` finishing and on the kernel's ability to terminate the worker.
- The standard schema covers the portable checks of paths, statuses, tags and the query. Unicode tokenization, 64 terms, fully numeric Unicode tags and the lexical difference between `2` and `2.0` are checked by the runtime. Whether a selector belongs to the granted scope is decided at call time.
- In the documented launch, `-I` limits the environment's influence on Python start-up. If the operator runs Python without `-I` and enables `PYTHONVERBOSE`, the interpreter's own diagnostics may appear before the server starts.
- The checks were limited to synthetic data and the official SDK. Claude Code and Codex settings and a real Knowledge Vault stayed outside this stage.
