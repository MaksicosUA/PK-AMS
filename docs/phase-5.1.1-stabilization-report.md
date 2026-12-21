# Phase 5.1.1 · MCP stabilization report

**5 December 2026 · Ready for a targeted independent review of three fixes.** The branch build is `0.4.3.dev1`. `feature/mcp-readonly` is based on `e02226bf8c38435c5468516b794f1f593a869f1f` (`v0.4.2`). The independent Phase 5.1 review report is kept outside this repository.

## Reproduction and verification of the fixes

| Defect | State before the fix | Change and evidence |
| --- | --- | --- |
| F51-01 · P2 · Version negotiation | A synthetic `server/discover` with an unsupported date returned `-32022` without `data`. | STDIO returns `supported` from the SDK list and the canonical `requested` date. A wire test received the list and repeated discovery with `2026-07-28` in the same session. A malformed version string returned a sanitized `invalid_params` without the original string. [MCP specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning) |
| F51-02 · P2 · Worker deadline | In a new regression test no answer appeared while the test coroutine that creates the process stayed blocked. The independent review's scenario with a 20 ms deadline returned in 251.4 ms. | In the same scenario in a regular Linux session the answer took **20.8 ms** with a 250 ms start delay. A supervisor holds one slot until clean-up, terminates a late process after a timeout or cancel and cancels an unfinished start on shutdown. Tests with a controlled delay and real child processes confirm it. A regular protocol cancel removed the process in 10.2 ms in a repeated measurement. |
| F51-03 · P3 · Selector schema | The validator of the published schema accepted `{}` for a read and a numeric `depth` without a root. The runtime rejected them. | The schemas got `oneOf` for `path` / `id` and a condition that a numeric `depth` needs `note`. A comparison test of all seven tools confirmed that schema and runtime agree for direct, nested, empty and null selectors. |

The new regressions are in `tests/test_mcp_stabilization.py`. All 16 earlier test files and 19 modules of the stable core are kept byte for byte.

## Tests and security

| Check | Result |
| --- | --- |
| Source tree | `python -m unittest discover -v` with `PYTHONPATH=src`. **130 of 130**, 51.724 s. |
| Freshly installed wheel | Offline build and installation with the `mcp` extra. **130 of 130** without `PYTHONPATH`, 69.115 s. `uv pip check` passed. |
| Wheel match | All 27 wheel modules match the verified code. SHA-256: `bdf6ba6da2f31e1b04811ab1d6236b55111f7b7c89f47ef4982a0e688902519b`. |
| Landlock and protocol | Linux x86_64 `6.8.0-151-generic`, CPython 3.12.3, a regular user, Landlock ABI 4. Checked: `NoNewPrivs`, the write block, the old handshake, discovery, request cancel, refusal of a foreign synthetic root and a start with the example client arguments through the SDK. |
| Scope and output | The earlier checks of empty and isolated permissions, hidden targets, IDs, graph, search, backlinks and sanitization passed again. File resources and write tools remain absent. |

[Tool schemas](mcp-tools.md) · [Security boundaries](mcp-security.md) · [Check commands](mcp-testing.md)

## Repeated benchmark

The same Phase 5.1 scenario on the installed wheel through local STDIO and the official SDK. 12 sequential measurements per operation and size. Request time includes creating the worker, auditing the projection and serialization. The nearest-rank p95 here equals the slowest of the 12 runs.

| Visible notes | Start and list, ms | Read p50 / p95, ms | Search p50 / p95, ms | Graph p50 / p95, ms |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 1147.9 | 449.7 / 526.2 | 450.9 / 483.7 | 447.1 / 458.4 |
| 54 | 1137.9 | 554.3 / 560.5 | 566.2 / 582.1 | 567.2 / 584.5 |
| 204 | 1161.6 | 889.1 / 951.4 | 905.2 / 939.6 | 890.5 / 941.9 |

## Remaining limits

- Even after `timeout` is returned, the slot stays taken until the supervisor removes the process. When the process physically ends depends on the scheduler and the kernel. The 2 or 4 second budget concerns the handler's answer; STDIO back-pressure is governed by a separate budget.
- Landlock blocks file writes and TCP within the described policy. It does not provide full OS isolation of reads. The data source stays the built-in synthetic vault; connecting real data needs a separate decision.
- The example configurations were checked by running their arguments through the SDK. End-to-end Claude Code and Codex sessions and global settings are outside this check.

No commits or tags were created. Tag `v0.4.2` and the stable core are kept. Phase 5.2 has not started.
