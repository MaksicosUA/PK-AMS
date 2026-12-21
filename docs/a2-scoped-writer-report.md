# Agent Feeds A2 · Scoped writer mode

**10 December 2026 · `v0.4.2` + A2 · `feature/scoped-writer-docs`.**

Stage A2 lets the Agent Feeds runner write while Obsidian is open. Only creating new notes in `*/agent-feeds/**`, archiving them into `09_archive/agent-feeds/**` and recovery of its own moves are allowed. The mode is described in the [README](../README.md#scoped-writer-mode), the decisions in the [architecture decisions](decisions.md#agent-feeds--a2--scoped-writer-mode).

## Changes

| Commit | Task | Content |
| --- | --- | --- |
| `b2a52ff` | A2-1 | `create --metadata`: the standard's editable fields in one atomic operation with `create` and `--register`. The input object is copied once, and keys must be strings. |
| `2cabfde` | A2-1b | The same single-copy rule for `patch`. |
| `5ed8ee4` | A2-2 | `--scoped-writer` and `--scope`: folder checks in the services and the CLI, plus a mandatory re-check in the write session before every file operation. In this mode an existing note is never overwritten. |
| `7610aef` | A2-3 | 13 tests of forbidden operations and attempts to leave the folders. |
| `419899d` | A2-4 | 3 tests of archiving with links. |
| `e7f6e70` | A2-5 | 4 tests of the vault lock, a race with an external writer and recovery. |
| `5a081a2` | A2-6 | README, architecture decisions and architecture. |

Since the MCP pilot merge, 10 files changed: 714 lines added, 21 removed. Source code changed in four modules: `write_storage`, `write_service`, `archive`, `cli`. The MCP adapter imports none of them.

## Verification

| Check | Result |
| --- | --- |
| Full suite | **140 tests, OK, 4 skipped.** The MCP adapter modules were skipped because the environment has no MCP extra. Before the stage there were 102 tests. |
| New mode tests | 20 tests in `tests/test_scoped_writer.py`. Three sequential runs passed. Copilot reported 10 stable runs out of 10. |
| New `create --metadata` and `patch` tests | 15 tests in `tests/test_write_service.py` and 3 in `tests/test_cli.py`. |
| Mutation check | The tests caught all 17 deliberate breakages: the input copy in `create` and `patch`, the key type check, the `Mapping` check, the storage layer, the overwrite ban, the requirement to stop Obsidian, `refuse_scoped`, segment case, the `agent-feeds` segment, the archive target, the CLI flag combination, the link check during a move, the recovery boundary, atomic publishing without overwrite and the exclusive lock. Each breakage was made in a copy of the code in a temporary directory. |
| CLI on a synthetic vault | 21 scenarios: allowed `create` and `archive`; `scope_denied` for a path outside the folder, a segment in another case, `patch`, `replace-body`, `register`, `restore` and an archive outside `09_archive/agent-feeds`; `unsafe_path` for `..` and a symlinked directory; `invalid_scope` for invalid folders and flag combinations. The regular mode still requires `--external-writers-stopped`. |
| Storage layer directly | Publishing outside the folder, overwriting an existing note, reading an archived file for change and deleting outside the folder return `scope_denied` even when the service checks are bypassed. |
| Links | Moving a note with an incoming link by file name is allowed, and backlinks find it after archiving. A full-path link blocks the move with `move_link_conflict`. |
| Race with Obsidian | A file created by an external process at the moment of publishing was not replaced. The command returns `already_exists`, and the temporary file is removed. |
| Recovery | After SIGKILL right after the archive copy was published, recovery in the scoped writer mode completes the move. An unfinished move outside the folders returns `scope_denied`, and the regular mode then completes it. |
| Git | `git diff --check` passed for every commit. The service files `.workflow/` and `.aider*` are ignored. The `main` tree after merging PR #2 was byte-identical to the branch. |

The runs were done on Linux with Python 3.12.3. Control runs were limited to CPUs 0 and 1 and nice 10.

## Review

The first code and tests of A2-1, A2-1b, A2-3, A2-4 and most of A2-6 were written by a local Qwen model through aider. Each iteration was checked item by item against the task, with an own test run and a mutation check.

| Iteration | Copilot | Result |
| --- | --- | --- |
| A2-1 | A blocking remark: a mutable `Mapping` passed validation with one key set and wrote another. Three optional remarks on tests. | The scenario was reproduced. It cannot be reached through the CLI, because JSON gives a plain `dict`. Fixed in A2-1, and for `patch` in A2-1b. |
| A2-1 follow-up, A2-1b, A2-3, A2-4 | Not done: the limit was used up. | A mutation check instead of a second review. |
| A2-2 | No remarks. Path traversal, symlinks and hard links, Unicode and case, the recovery journal and the regular mode were checked. | The refusal for hard links was also confirmed in the read layer. |
| A2-5 | One optional remark: the pipe and process clean-up was registered after `start()`. | Fixed before the commit. A simulated `fork` failure left no open resources. |

The core of the A2-2 mode and the A2-5 tests were written by Claude; for these changes Copilot's review in PR #2 is independent. Copilot reviews the documentation and this report in PR #3.

## Open questions

1. The MCP adapter tests were not run in this environment. The adapter does not depend on the changed modules, but a full run with the MCP extra should be done before the next release.
2. The version number stays `v0.4.2`. A new package version and wheel are approved separately.
3. The Agent Feeds section of the vault's own `AGENTS.md` is added by the user before stage A4.
4. A move does not rewrite incoming links. A full-path link to a machine note blocks its archiving, and the runner should report this in its digest.
