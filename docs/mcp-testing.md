# MCP testing · Phase 5.1.3

Run on Linux with Landlock ABI 4 or newer and Python 3.12, in an isolated environment. The base constraints stay in `constraints-v0.4.1.txt`. `constraints-mcp-phase5.1.txt` pins the verified set of direct and transitive pilot dependencies for Linux x86_64 and CPython 3.12.

```bash
python3.12 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -c constraints-mcp-phase5.1.txt '.[mcp]'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv-mcp/bin/python -m unittest discover -v
```

To check a wheel separately, install it with the `[mcp]` extra into another environment and run `python -m unittest discover -v` from the tests root without `PYTHONPATH=src`. The SDK client in the tests starts a child process on the installed package and checks the regular legacy handshake and discovery of protocol 2026-07-28.

```bash
.venv-mcp/bin/python -B benchmarks/mcp_readonly_benchmark.py
```

The tests use built-in synthetic records, a temporary trap file and neutral text markers. The matrix covers an empty, a single and a project scope, hidden notes by path and ID, archive grants, frame size and rate, concurrency, worker termination on timeout, the write block on Linux, sanitization and the inertness of instructions found in a note. A control run with a forbidden external path must end before any vault is read.

Separate stabilization regression checks:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv-mcp/bin/python -m unittest -v \
  tests.test_mcp_stabilization tests.test_mcp_final_stabilization tests.test_mcp_reliability
```

They check a repeated negotiation on the same STDIO connection, the selector rules of all seven tools, a synchronous 250 ms `Popen` delay against a 20 ms budget, repeated timeouts, cancellation and EOF. The official SDK client receives the published schemas and calls all six tools with UUID selectors. An independent validator compares the Draft 2020-12 schemas with the server-side validation.

The Phase 5.1.3 regressions check SIGINT and EOF, FIFO and cancellation, a deadline while waiting, the protocol answer to moderate overload, closing at the hard limit, sanitized diagnostics, `PYTHONVERBOSE=1` and the search contract. Run heavy checks one after another on one or two available logical cores, with low priority and a time limit. Some command sandboxes can block the local `asyncio` wake-up through a Unix socketpair; check STDIO in a regular Linux session with the server's own Landlock.

For the benchmark, use two available CPU numbers from `taskset -pc $$`.

```bash
taskset -c 0,1 nice -n 10 timeout --kill-after=5s 210s \
  .venv-mcp/bin/python -B benchmarks/mcp_readonly_benchmark.py
```

[Phase 5.1.3 results](phase-5.1.3-stabilization-report.md) · [Phase 5.1.2 results](phase-5.1.2-stabilization-report.md) · [Phase 5.1.1 results](phase-5.1.1-stabilization-report.md) · [Initial Phase 5.1 check](phase-5.1-report.md)
