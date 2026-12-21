# Phase 5.1.2 · Final MCP Stabilization

**5 December 2026 · `0.4.3.dev2` · `feature/mcp-readonly`.**

Two fixes were made after the repeated independent review of Phase 5.1.1 (the review report is kept outside this repository). Below are the implementation checks for the next targeted independent review.

| Defect | Fix | Result |
| --- | --- | --- |
| F51-02 · P2 | The native `Popen` and `wait` run in an executor. The supervisor allows one start, run and clean-up cycle per STDIO session. | A 20 ms budget with a synchronous 250 ms delay. The `timeout` answer came in 21.2–21.3 ms on `dev2`. On `dev1` the original scenario returned in 250.7 ms, and the new regression test reproduced the delay at 252.0 ms. |
| F51-03 · P3 | A shared UUID type keeps the canonical UUIDv4 pattern and sets a minimum and maximum length of 36 characters. | 66 schema/runtime parity checks in six tools. The SDK ran 24 checks over STDIO, including accepting the canonical value and rejecting LF, CRLF and a space. On `dev1` the test found six mismatches for a trailing LF. |

## Deadline and life cycle

The output channels stay asynchronous and limited. `Popen` happens in a thread created after Landlock is applied. The slot limits the executor's work on behalf of the supervisor to one start or one wait for exit. When a request ends by timeout or cancel, the supervisor marks the start as stopped. If the process appears later, it is terminated before anything is written to its stdin, its channels are closed and it is reaped.

- A new test repeated four timeouts and one cancel during a synchronous start. In all five cases a parallel request got `busy`, the child process was terminated and its exit status collected, and the number of open descriptors returned to the original. The next request succeeded.
- A scenario with a 650 ms delay in a STDIO session got `timeout` and a `ping` answer before the start finished. EOF arrived while waiting for a start that took longer than 250 ms. The server waited for the child PID to be cleaned up and exited with code 0.
- The original asynchronous scenario with a 250 ms delay was repeated. With a 20 ms budget the answer arrived in 20.7 ms. The slot stayed taken during clean-up.
- In one STDIO session, five protocol cancels and four successful requests were repeated. At most one worker existed at a time. Between requests there were 0 workers and 8 open descriptors. The median clean-up after a cancel was 5.5 ms. A separate repeat of six timeouts with late PIDs left 7 descriptors after each cycle.
- On Linux with Landlock ABI 4 the executor had `NoNewPrivs=1`. A separate check confirmed that a process created by the new start path cannot write to the synthetic fixture.

## Published schemas and compatibility

The official SDK 2.3.0 received the schemas through `tools/list`. An independent Draft 2020-12 validator compared all six UUID selectors with Pydantic. The checks covered LF, CRLF, leading and trailing spaces, a tab, the Unicode line separator, NUL, an uppercase Latin letter, a full-width digit and a UUID of another version. The original 50 field-dependency scenarios also matched in all seven schemas.

The body of the F51-01 sanitizer is byte-identical to `dev1`. In the same STDIO process an unsupported version returned `-32022` and the allowed version list, and a repeated discovery with a supported version passed. Compatibility was checked with the official SDK in legacy and modern modes. Real Claude Code and Codex clients are the subject of a separate check. [MCP Tools contract](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)

## Reproduction and integrity

| Check | Result |
| --- | --- |
| Source tree | **135/135** in 57.804 s with `PYTHONPATH=src`. |
| Installed wheel | **135/135** in 77.244 s without `PYTHONPATH`. Offline build, a clean environment with `[mcp]` and a successful `uv pip check`. |
| Earlier tests | All 130 passed in both runs. The 17 earlier test files are byte-identical. |
| Core and Git | All 19 core modules match `v0.4.2`. `HEAD` and the tag commit are `e02226bf8c38435c5468516b794f1f593a869f1f`. The annotated tag object is `45e41a5c311544422d15bd8de869ebaa7107f0e8`. All `.git` files kept their checksums. |
| Wheel SHA-256 | `bc91cbe851d8432d7cec004abd4de9e4d8403315c09b1e3103960da9a33e9009`. The 28 Python modules in the wheel match the source. |

Run the targeted check from the working tree on Linux with Landlock ABI 4+.

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv-mcp/bin/python -m unittest -v \
  tests.test_mcp_final_stabilization tests.test_mcp_stabilization
```

## Limits of the check

The OS scheduler and STDIO back-pressure affect when a frame is delivered. If the kernel delays starting or ending a process, the deadline answer and the clean-up have separate timings. The supervisor holds the slot, and after EOF the server waits for the clean-up to finish. The checks used synthetic data, and the working scope stays limited to the synthetic vault.

The previously documented difference for the numeric JSON value `2.0` outside a UUID selector remains. It is described in the [tool contract](mcp-tools.md).
