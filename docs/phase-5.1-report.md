# Phase 5.1 · Local MCP check

**5 December 2026 · Ready for an independent review on a synthetic vault.** The working branch `feature/mcp-readonly` is based on `e02226bf8c38435c5468516b794f1f593a869f1f` (`v0.4.2`). The base 19 modules and 15 test files are unchanged. The branch build has its own version `0.4.3.dev0`.

## Readiness

- Seven read-only tools on top of the existing services, with typed schemas and two output formats for SDK clients. [Architecture](mcp-architecture.md) · [Tools](mcp-tools.md)
- Successful SDK lifecycle tests cover the legacy initialize and discovery of 2026-07-28. Examples of running it from Claude Code and Codex are in the architecture document. Global client settings were not changed. Compatibility was checked with the official SDK client.
- No real vault was connected. The installed adapter rejected its path as a root option, a note grant and a project grant. Fixture tests confirmed a refusal for an external path, a symbolic link and unknown fields, the same answer for a missing and a hidden target, hidden data cut off before indexing, and a re-check before output.
- Boundary tests confirmed the limits on frames, rate, response size, depth and concurrency, worker termination on cancel and timeout, and the block on file mutations and TCP bind. Write and resource requests were refused. Untrusted instructions stayed text. [Security boundary](mcp-security.md)

## Reproducible checks

| Check | Result |
| --- | --- |
| Tests from the source tree | 123 of 123: 98 earlier and 25 new. 54.691 s. |
| Tests from a freshly installed wheel with the `mcp` extra | 123 of 123, without `PYTHONPATH=src`. 70.288 s. |
| Package | Offline wheel build; the compatibility check of installed dependencies passed. CPython 3.12.3, Linux x86_64. |
| Dependencies | The official SDK is pinned as `mcp==2.3.0`. Among 31 checked PyPI package and version pairs, OSV returned no matches. |

Wheel SHA-256: `3b6d5b9ea6850c14078b2abc294b12d671d54be15041e62e797febf6708eae37`. [Check commands](mcp-testing.md) · [SDK](https://pypi.org/project/mcp/2.3.0/) · [OSV](https://osv.dev/)

## Performance

Installed wheel, local STDIO, the official client in legacy mode. 12 sequential measurements per tool and size. Request time includes a new worker, building the allowed projection, the core operation and serialization. A separate column shows one server start together with the handshake and the tool list. With 12 measurements, the nearest-rank p95 equals the slowest one.

| Visible notes | Start and list, ms | Read p50 / p95, ms | Search p50 / p95, ms | Graph p50 / p95, ms |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 1353.0 | 473.8 / 560.5 | 469.9 / 516.7 | 497.9 / 573.4 |
| 54 | 1229.9 | 619.0 / 694.0 | 649.0 / 690.0 | 597.3 / 613.5 |
| 204 | 1231.6 | 952.3 / 990.9 | 920.2 / 989.1 | 858.6 / 919.0 |

## Limits of the conclusion

Only the built-in synthetic data was checked. Linux Landlock ABI 4 is required at start. The scope is fixed for the life of the process; changing permissions needs a restart. A short-lived worker gives a hard end to each request and no cache between requests, but starting it adds latency. The measurements concern one local session. Connecting a real vault, FastAPI or a network transport needs a separate stage and a security decision.
