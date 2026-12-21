# Stable Core Release report v0.4.2

**5 December 2026 · GO for the local Stable Local Core MVP.** The source code, tests, benchmarks and package configuration match the version that passed the independent review. The release changes concern documentation and ignore rules.

## Repeated check

| Check | Result |
| --- | --- |
| Match with v0.4.2 | 38 code, test, benchmark and configuration files are byte-identical to the snapshot of the independent review. |
| Automated tests | 98 of 98 from the source tree in 33.403 s. 98 of 98 from a freshly installed wheel in 32.918 s. CPython 3.12.3, Linux x86_64. |
| Wheel | Offline build and installation into a clean environment. Dependency compatibility confirmed. All 19 wheel modules are byte-identical to the independently verified artifact. The metadata contains the current README. |
| CLI | `--help`, the JSON audit, a read by UUID, Unicode search, the graph and `recovery-status` passed on a synthetic fixture. |
| Read-only audit before sync | 0 errors, 19 legacy warnings, complete ID inventory, recovery `clean`. The original files matched before and after the audit. |
| Backup check | Two synthetic archives were encrypted with GnuPG AES-256. After decryption the SHA-256 sums of the archives and the files matched. The index, uncommitted and untracked files of the test vault were restored. The audit and the Git state matched. A damaged ciphertext was rejected. |

SHA-256 of the verified wheel: `e95a322559d7acb99fa5563a4930cf7faffada0e857a1641bff389ca40399447`.

## Release scope

- Supported: the local CLI, YAML 1.0, audit, search and graph, guarded writes, archiving and recovery.
- Server-side MCP and FastAPI, RAG, SeekRelay and remote deployment are planned. The requirements of the future boundary are in the [server boundary design](server-security-boundaries.md).
- Writing to the vault requires a single writer. Tests of behaviour on power loss and on other file systems are outside the verified configuration.
- The verified backup procedure is ready for an independent medium. No real backup and no program Git bundle were created during this check.

[Release Notes](../RELEASE_NOTES.md) · [Architecture](architecture.md) · [Backup and recovery](backup-and-recovery.md)
