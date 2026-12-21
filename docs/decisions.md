# Knowledge Service · agreed architecture decisions

## MVP decisions

1. Markdown in the Knowledge Vault is the single source of truth for the content, metadata and identity of a note. The catalogue and the link graph can be rebuilt from the files.
2. The service is written in Python 3.12+ with Pydantic v2 and ruamel.yaml. The local file adapter starts with Linux.
3. Registration generates a UUIDv4 for new IDs. Existing identifiers are read as opaque strings.
4. The default access mode is read-only. Writes are allowed only in an explicitly activated exclusive mode.
5. Removal from the active set happens through archiving. The archive keeps the original type, the ID and the text.
6. Migrating legacy notes needs a separate approval. A missing version is no reason to fill in a file automatically.
7. Code, test fixtures and future service state live outside the Knowledge Vault.
8. MCP, FastAPI, RAG and SeekRelay will be connected after the base MVP, through adapters to shared service scenarios.

## Phase 1 scope

Phase 1 covers root configuration, models of nine note types, safe reading and YAML validation, SHA-256 revisions, the catalogue, basic links and backlinks, the audit and a local CLI. Tests use synthetic directories. The real vault is used for the final audit in read-only mode.

The Obsidian root defines the link namespace, and `knowledge_root` defines the access boundary. Template sources, attachments and service documentation can be link targets but are excluded from the note catalogue and the YAML 1.0 check. An empty ID of an active valid note means the draft state. An unknown string version gets its own diagnostic. Links are checked locally.

## Phase 2 scope

Phase 2 adds note creation, editing of defined fields, replacing the Markdown body and ID registration. The operator must stop Obsidian, sync and all other writers before activating Write Mode. The `flock` lock works between the service's processes on one Linux host. At start it is taken on the descriptor of the vault root directory itself, so it is the same for all processes and needs no lock file.

An update requires the exact SHA-256 revision. A write uses an exclusive temporary file in the target directory, `fsync` of the file and the directory, `renameat2(RENAME_NOREPLACE)` for creation and `os.replace` for updates. On an uncertain result the operator reads the actual revision again before repeating the action. A preview creates no files and does not reserve the generated ID.

Archived and legacy notes are read-only in this phase. Archiving and moves with a recovery journal belong to Phase 3. All write tests run on isolated fixtures.

## Phase 3 scope

- Archiving and restoring are protected by the expected revision of the source. The target is published without overwriting. The logical delete command delegates to archiving.
- Before a move, the ID, path spelling variants and changes in link resolution are checked. Changes to backlinks need a separate approved edit.
- A durable intent is recorded before the target note appears. The target's bytes and identity are checked before the source is removed. A private journal outside Obsidian holds one unfinished record per vault plus terminal history records.
- Recovery re-evaluates file states and, before removing the source, also links and IDs. On a mismatch all files and the current intent are kept for a manual check.
- Write Mode and stopped external writers are required for Archive, Restore and Recover. Preview and Recovery Status run read-only.

## Phase 4 scope

- The search projection and the graph are built in memory from the same Markdown audit. Every CLI run forms a fresh read-only snapshot and returns the audit diagnostics together with the results.
- Search uses Unicode NFC, casefolding, unified apostrophes, exact words and fixed weights. Filters are combined with AND. Pagination over an unchanged snapshot uses the score and a stable path order.
- The graph includes actual links from the audit. Traversal and orphan detection count confirmed links between visible notes. The archive is hidden by default; legacy notes keep identification by path.
- Traversal is limited in depth, nodes and edge pages. Ambiguous and unresolved edges are marked and can be paged. Project context separately limits the characters of Markdown excerpts.
- Persistent indexes, network adapters and automatic creation of semantic links belong to separate approved stages.

## Phase 4.1 scope

- ID uniqueness is checked against a complete, stable inventory. If uniqueness cannot be confirmed, addressing by ID and content writes to a registered note are blocked. An explicit read by path stays available. A known ID of an invalid note is reserved, and a known conflict is returned with its own code.
- The audit reads the recovery state and returns a safe structured status. Pending, manual review or an impossible check give a non-zero result. Only the dedicated recovery operation may change the journal.
- Create and Move check whether existing links would change their target, using shared resolution rules. The audit and queries distinguish the file state of an edge from the validity of its type. A rejected edge stays as evidence, and an actual legacy target carries an explicit "unconfirmed type" mark.
- Protective limits of a server process, per-resource authorization and the agent tool profile are recorded as a separate design. Connecting to a real vault needs a check of the implemented mechanisms and a separate approval.

## Phase 4.2 scope

- The canonical journal address and its binding to the Knowledge Vault are kept. Reading the journal does not depend on permission to create it at that location. Creating and updating the journal and changing the vault require the journal to be outside the configured Obsidian root.
- A typed link needs valid source metadata. The audit keeps a rejected YAML link and its diagnostic, and the graph and search exclude it from membership. Actual Markdown links stay as navigation data.
- The catalogue separates nested Python metadata by copying on creation and on read, and returns read-only maps. Rebuilding the graph and search uses a new snapshot. This keeps YAML types and round-trip write scenarios.

## Phase 5.0 · Preparing the local release

- The Stable Local Core MVP is fixed on the independently verified v0.4.2 core. Release preparation covers documentation, a wheel check and an independent backup plan.
- The program repository and the private Knowledge Vault have separate Git boundaries and separate backups. The program repository is assembled from an explicit list of files.

## Agent Feeds · A2 · Scoped writer mode

- `create --metadata` sets the standard's editable fields in one atomic operation with `create` and `--register`. Validation is the same as for `patch`. The input object is copied once and keys must be actual strings, so a mutable `Mapping` cannot pass validation with one key set and write another. The same rule applies to `patch`.
- `--scoped-writer` allows writes while Obsidian is open, only for operations that do not change existing notes: creating new files in `*/agent-feeds/**`, archiving them into `09_archive/agent-feeds/**` and recovery of its own moves. All other commands return `scope_denied`.
- Two layers check the boundary: the service commands and CLI, and the write session before every file operation. The second layer keeps a new command or a service bug from bypassing the rule.
- Folders are compared segment by segment, case-sensitively. Symbolic and hard links, `..` and leaving the vault are rejected by the existing read layer.
- A move does not rewrite links. Machine notes link to each other by file name, and a full-path link blocks archiving.
- Single Writer mode stays mandatory for all other writes to the vault.
