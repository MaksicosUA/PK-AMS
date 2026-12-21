# Architecture of the Stable Local Core MVP v0.4.2

Markdown with YAML 1.0 is the source of truth. Code and dependencies live outside the Knowledge Vault. The repository uses trusted Linux directory descriptors, checks file types and limits the read scope. The CLI separates arguments and output format from the domain rules.

## Execution flows

| Flow | Components and guarantees |
| --- | --- |
| Read and audit | `config`, `repository`, `yaml_codec`, `domain`, `audit`. Revisions from bytes, a stable inventory, explicit schema/legacy states, fail-closed for an uncertain ID inventory. Recovery diagnostics also work for nested vaults. |
| Search and graph | `links`, `search`, `knowledge_graph`, `query_types`. A reproducible in-memory projection, deterministic results, pagination, a context budget. The audit distinguishes the physical path from the domain validity of an edge. |
| Write | `write_service`, `write_storage`, `yaml_writer`. Explicit Write Mode, locking, an expected SHA-256 revision, re-check and atomic publishing. The scoped writer mode allows only creating and archiving in `agent-feeds` folders without stopping Obsidian. |
| Archive, Restore and Recovery | `archive`, `move_links`, `journal`. Target and link checks, a durable intent, file identity checks and repeatable recovery. A mismatch needs a manual review. |
| Adapter | `cli`, `query_cli`. Local commands, JSON and dry run for the supported scenarios. |

The catalogue owns its own snapshot and returns copies of nested metadata. Search and graph rebuild their projections from a new snapshot after data changes. Reading every document and checking the inventory detect changes, but do not create a transactional snapshot while someone else is editing. Markdown bodies, diagnostics and graph results are the operator's local data.

The Single Writer flag requires stopping other writers, including Obsidian and sync. `flock` coordinates the processes of this service on one local Linux host. The canonical write journal lies outside the configured Obsidian root. A failure after a possible publish returns `CommitUnknown` and needs a check of the actual revision or a recovery. The exception is the scoped writer mode: it does not need Obsidian to be stopped, but never changes existing notes and works only in the folders `*/agent-feeds/**` and `09_archive/agent-feeds/**`.

## Component status

| Component | Status in v0.4.2 |
| --- | --- |
| YAML 1.0, repository, audit and catalogue | Implemented and verified for the Stable Local Core MVP. |
| Search, project context and graph | Implemented as read-only projections. |
| Local CRUD, Archive/Restore and Recovery | Implemented. Writes are available under Write Mode and Single Writer, and for Agent Feeds in the scoped writer mode. |
| Local CLI | The verified release adapter. |
| MCP and FastAPI | Requirements design. Starting the implementation and server permissions need a separate approval. |
| RAG, Qdrant, SeekRelay and remote deployment | Future integrations. |

The agreed invariants are in the [architecture decisions](decisions.md), and the conditions for a future integration in the [server boundary design](server-security-boundaries.md). Restoring a backup has its own [verification plan](backup-and-recovery.md). How the service is used by the rest of the system is shown in the [system overview](system-overview.md).

The program repository is limited to the package directory. Local agent instructions, private review reports and the vault stay in directories separate from the program index. Backups of the working tree and of the vault are verified independently. [Release check evidence](stable-release-report.md)
