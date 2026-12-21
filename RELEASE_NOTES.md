# PK & AMS Knowledge Service v0.4.2 · Release Notes

**Stable Local Core MVP · 5 December 2026**

v0.4.2 is the stable local core of PK & AMS. Markdown and YAML 1.0 stay the source of truth. The default access mode is read-only. The final independent review gave a **GO for the Stable Local Core MVP**.

## What is available

- Reading and auditing nine note types, SHA-256 revisions, checks of IDs, links and backlinks. Legacy notes are available by path.
- Full-text Unicode search, filters, pagination, the knowledge graph and project context. The archive is excluded by default.
- Guarded local writes with a revision check. Archiving and restoring check links and use a durable recovery journal.

## What was stabilized in v0.4.2

- A clean nested vault supports reads by ID. An unfinished, unavailable or damaged journal still blocks addressing by ID.
- An invalid YAML link stays visible in the audit and the graph and does not count as confirmed membership.
- Nested metadata is isolated from caller objects, and the catalogue reconciles path and ID.

## Installation and check

You need Python 3.12+ and a local Linux environment. From the project directory:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -c constraints-v0.4.1.txt .
```

For a verified wheel, pass its path instead of `.`. Run the first check with the `audit` command on your own directory, as described in the [README](README.md).

The release check covered 98 tests from the source tree and from the installed wheel on CPython 3.12.3 and Linux x86_64. Mutations require a single writer. Failure tests cover process interruption; behaviour on power loss and on other file systems needs a separate check.

MCP and FastAPI are still at the design stage. The approval of the local release covers the local CLI and core. Connecting a server interface to a real vault needs a separate decision after its safeguards are verified. [Architecture and component status](docs/architecture.md)

To verify a copy of the program or the vault, use the [backup and recovery plan](docs/backup-and-recovery.md). [Release check report](docs/stable-release-report.md)
