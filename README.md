# PK & AMS Knowledge Service v0.4.2 · Stable Local Core MVP

A local Python service for reading, searching, the link graph, auditing, guarded writes and recoverable archive moves of Markdown notes in PK & AMS. Read-only is the default mode. An independent review confirmed that the v0.4.2 local core is ready. [Release Notes](RELEASE_NOTES.md) · [Changelog](CHANGELOG.md) · License: [MIT](LICENSE)

The scope of the local release and the status of its components are described in the [architecture](docs/architecture.md) and the [architecture decisions](docs/decisions.md). Verifying an independent backup is described in the [recovery plan](docs/backup-and-recovery.md).

The stable v0.4.2 covers the local CLI and core. The Phase 5.1 branch adds a [read-only MCP pilot](docs/mcp-architecture.md) for built-in synthetic data. FastAPI, RAG, SeekRelay and remote deployment remain planned. [Stable release report](docs/stable-release-report.md)

How this service fits into the larger system (scheduled agent tasks, a local model, a job tracker) is shown in the [system overview](docs/system-overview.md); the scheduler's n8n workflows are described in [docs/workflows.md](docs/workflows.md).

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ks-flow-dark.svg">
  <img alt="Knowledge Service request flow: a command passes the root limits, a safe read with directory descriptors, YAML parsing with a SHA-256 revision and an audit of IDs, links and recovery state; queries then search or walk the graph on that snapshot and answer with text or JSON; writes happen only with write flags and pass a write gate, the vault lock, the revision check, a link check and an atomic publish; archive and restore record a durable journal that recovery uses after a crash; unsafe paths, duplicate IDs, scope, revision and link conflicts refuse the request." src="docs/assets/ks-flow-light.svg">
</picture>

Every command reads the vault fresh: safe file access, YAML 1.0 validation, a SHA-256 revision of each file and an audit of IDs and links. Queries run on that snapshot. Writes are off unless you ask for them, and then each one must pass the write mode check, the vault lock, the expected revision and a link check before an atomic publish; moves also go through a durable journal, so an interrupted move can be recovered.

## Getting started

You need Python 3.12+, Linux with `/proc/self/fd` available, and the dependencies from `pyproject.toml`. Create the environment in this project's directory or anywhere else outside the Obsidian vault.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -c constraints-v0.4.1.txt .
```

Put your Obsidian root into `ROOT`. The examples use a sample fixture and the note `02_projects/Example.md`. By default, the parent directory of the Knowledge Vault is used for internal links. If Obsidian opens `KnowLedgeVault` itself as a separate vault, pass the same path to both `--vault-root` and `--obsidian-root`.

```bash
ROOT='./fixtures/Obsidian'
VAULT="$ROOT/KnowLedgeVault"
.venv/bin/knowledge-service --vault-root "$VAULT" --obsidian-root "$ROOT" audit
.venv/bin/knowledge-service --vault-root "$VAULT" --obsidian-root "$ROOT" --json list
.venv/bin/knowledge-service --vault-root "$VAULT" get --path '02_projects/Example.md'
.venv/bin/knowledge-service --vault-root "$VAULT" backlinks --path '02_projects/Example.md'
```

`get` and `backlinks` accept `--path` or `--id`. Command paths are relative to `knowledge_root`. `get` prints the body, and `--json get` also returns the metadata and the SHA-256 revision. The catalogue, the audit and ID resolution read the current file tree and build no persistent index. The JSON audit returns a summary and diagnostics without note bodies. Exit codes: `0` for a successful command, `1` for integrity errors or warnings in `audit --strict`, `2` for a configuration error, a bad argument or an unavailable target.

## Search and the knowledge graph

`search` looks for whole Unicode words in the title, the Markdown body and the tags. For legacy notes the path is searched too. NFC, Unicode casefolding and unified apostrophes support Ukrainian, English and Russian text. Different letters, such as `е` and `ё`, stay different. Every word of the query must occur in at least one of the fields. An empty query lets you use filters only.

Filters are combined with AND. Repeated `--tag` requires all tags; repeated `--project` requires all confirmed YAML `projects` links. A project is given as a relative note path or a registered ID. The bounds `--created-from`, `--created-to`, `--updated-from` and `--updated-to` are inclusive and use `YYYY-MM-DD`. Type and status match the exact YAML values. In legacy results the ID, type and status are empty, and filters on missing metadata never select such notes.

For each distinct word, the title adds 8 points, tags 5, the body 2 for each of the first three occurrences, and a legacy path 2. An exact match of the query word sequence with the title adds 10 points. Results are ordered by descending score, then by the normalized path and the actual path to break ties. A JSON result holds the ID when present, the path, the SHA-256 revision, the score and a snippet of up to 180 characters. `--limit` takes 1–100, and `next_offset` points to the next page. Between separate runs the page order may shift if the input files changed.

```bash
.venv/bin/knowledge-service --vault-root "$VAULT" --json search 'архів recovery' \
  --type project --status active --tag documentation --created-from 2026-01-01 --limit 5
.venv/bin/knowledge-service --vault-root "$VAULT" --json search \
  --project '02_projects/Example.md' --updated-to 2026-12-04 --offset 0
.venv/bin/knowledge-service --vault-root "$VAULT" --json project-context \
  --path '02_projects/Example.md' --depth 1 --max-chars 2000
.venv/bin/knowledge-service --vault-root "$VAULT" related \
  --path '02_projects/Example.md' --depth 2
.venv/bin/knowledge-service --vault-root "$VAULT" --json graph --limit 20 --edge-limit 50
.venv/bin/knowledge-service --vault-root "$VAULT" --json orphans --limit 10 --offset 0
```

- `project-context` takes a managed note of type `project` or an explicitly chosen path to a legacy project. It returns the root, the confirmed members and related notes. Project members take priority at the first step. The excerpt budget is 0–50,000 characters, 8,000 by default, up to 1,200 per document. Metadata and edges have separate limits.
- `related` and `graph` walk confirmed links in both directions and include the start node. Depth is 0–8, the node limit 1–100. `graph` without `--path` or `--id` shows the first visible nodes in a stable order; there `--depth` applies only with a start note.
- `orphans` lists notes with no confirmed links to other visible notes. Self-links and attachments stay in the report but do not raise the note's degree for this check.
- On edge pages `--edge-limit` takes 1–500, and `--edge-offset` continues from `next_offset`. Unresolved and ambiguous edges come first. The result holds their count and the total number of edges in the selection. For an ambiguous target up to 20 candidates are shown with their total count. Diagnostics in queries have a window of up to 100 records plus counters of all problems found. `audit` returns the full list.
- Archived notes are excluded by default; `--include-archived` widens the scope. A visible link to a hidden archive note is marked separately. Templates, attachments and service files are not indexed; they appear only as actual link targets.

The CLI builds a read-only snapshot from a fresh audit on each run. Repeated `SearchIndex` calls in Python can share one snapshot. Results with audit errors stay available, and the CLI returns code `1`. The method and measurements are in [docs/benchmarks.md](docs/benchmarks.md).

For a Python client, `AuditVault.run()` returns a shared `AuditReport`. Pass it to `SearchIndex` and `KnowledgeGraph` to work with the same snapshot. `SearchIndex.search()` returns a `SearchPage`. `KnowledgeGraph` provides `get_project_context()`, `get_related_notes()`, `get_knowledge_graph()` and `find_orphan_notes()`. The CLI converts arguments and serializes the returned models, so future adapters can reuse the filters, traversal and limits.

## Phase 4.1 guarantees

- Reads by ID and ID selectors in queries return `duplicate_id` for a known duplicate. An incomplete or unstable ID inventory returns `id_inventory_unknown`. Reads by path stay available. A content change of a registered note requires a confirmed single owner of the ID under the vault lock.
- `audit --json` reports `id_inventory_complete` and the `recovery` state. With a pending, damaged or unavailable journal the audit returns code `1`. `recovery-status` and `recover --dry-run` return `1` for `cancel_pending`, `complete_move`, `finalize_move` and `manual_review`. A clean or a confirmed completed state gives `0`. A refused access to the vault or the lock gives `2`, and an unknown publication result gives `3`.
- Create checks whether the new path would change the target of an already confirmed link. For example, a second note with the same name could make a short wikilink ambiguous. Dry run and write return `create_link_conflict` before publishing. A qualified path with a stable target stays allowed.
- The graph returns the file state of an edge together with `validity` and `validation_code`. `rejected` means that the file was found or left a diagnostic trace but the typed link was rejected. Such an edge stays in the report and in `rejected_total`, counts in `unresolved_total` and does not affect traversal, backlinks, project filters or orphans. `legacy_unverified` marks an actual link to a legacy note without a confirmed type; it can be used for navigation and has its own counter `legacy_unverified_total`.
- Snippets show the match in a long title, a tag and a legacy path too. Repeated headings keep compatible Markdown anchors with a linear number of suffix checks. YAML validation diagnostics use fixed safe messages. Purely numeric tags are rejected in YAML and in filters.

The verified dependency set in `constraints-v0.4.1.txt` also applies to v0.4.2. The minimum `markdown-it-py` version is 4.3.0. Earlier fixes are summarized in the [changelog](CHANGELOG.md).

## Phase 4.2 guarantees

- The read-only recovery check reads the canonical journal for a nested Knowledge Vault too. A clean journal allows reads by ID when the inventory is complete. A pending or damaged journal and access errors keep IDs unavailable. For writes the canonical journal must be outside the configured Obsidian root.
- An invalid source of a YAML link gives `invalid_note_source`. The rejected edge is visible in the audit and the graph, and project membership through it is not counted. Actual links from the Markdown body stay available as separate edges. Valid archived project members are available once the archive is included explicitly.
- The catalogue owns its own snapshot. It reconciles the path, the metadata ID and the indexed ID. Maps are read-only; nested metadata is copied on input and on retrieval. Changing a returned Python object does not change the catalogue, the graph or the search snapshot. To see new data, build a new snapshot.

The release check summary is in the [Release Notes](RELEASE_NOTES.md). The server boundary is described in the [server-layer security design](docs/server-security-boundaries.md).

## Write Mode

**Before Write Mode, close Obsidian completely and stop sync, editors and any other processes that may write to the vault.** Keep them stopped until the command finishes. The flags `--write --external-writers-stopped` confirm this condition. The service does not detect external writers. `flock` on the root directory descriptor serializes the service's own processes on one local Linux file system. Give `--lock-timeout` in seconds before the subcommand; the default is 5.

For trials, use the path of an **isolated fixture**. A preview needs no Write Mode flags.

```bash
DEMO='./fixtures/isolated/KnowLedgeVault'
NOTE='01_ideas/Нова ідея.md'
.venv/bin/knowledge-service --vault-root "$DEMO" --json create \
  --type idea --path "$NOTE" --title 'Нова ідея' --dry-run
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped create \
  --type idea --path "$NOTE" --title 'Нова ідея'
.venv/bin/knowledge-service --vault-root "$DEMO" --json get --path "$NOTE"
```

Before each update, set `REV` to the `revision` value from the previous successful read or write.

```bash
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped patch \
  --path "$NOTE" --expected-revision "$REV" --changes '{"status":"evaluating"}'
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped replace-body \
  --path "$NOTE" --expected-revision "$REV" --body-stdin
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped register \
  --path "$NOTE" --expected-revision "$REV"
```

`replace-body` also accepts `--body` instead of UTF-8 on stdin. `create` makes a draft with the type's initial status. The `create --register` flag assigns a UUIDv4 in the same atomic operation. Registering again with the current revision returns the existing ID without a new write. A stale revision returns `revision_conflict` and the actual revision. `--dry-run` returns the proposed revision without changing files; a UUID from a preview is not reserved. `create --metadata` takes a JSON object with editable fields (`status`, `author`, `projects`, `related`, `tags`, type fields) and sets them in the same atomic operation. The rules are the same as for `patch`: immutable fields, the `archived` status, values of other types and duplicate JSON keys are rejected.

For Create, the type's folder must already exist. Editing is available for valid active notes in the standard folders. Patch takes a JSON object and changes only the given fields. `null` is allowed for optional dates that the schema supports. A new note gets the private mode `0600`. An update keeps the regular access mode, owner and group. A write is refused if keeping the file's attributes would need ACLs, xattrs or special mode bits.

Publishing a new file requires `renameat2(RENAME_NOREPLACE)` support in libc, the kernel and the local file system. An update uses `os.replace`. The file and the target directory are synced with `fsync`. SHA-256 is checked on the temporary file before publishing and on the result after it. If the state after publishing cannot be confirmed, the CLI returns `commit_unknown`, the proposed revision and code `3`. For a single-file write, read the current revision again; for a move, check the journal with `recovery-status`. The audit reports hidden temporary files `.pkams-write-*.tmp` without reading their content.

## Scoped writer mode

The `--scoped-writer` mode lets Agent Feeds write machine notes while Obsidian is open. It replaces `--external-writers-stopped` and allows only three operations:

- `create` of a new note inside a `--scope` folder;
- `archive` of such a note into `09_archive/agent-feeds/…` with an explicit `--to`;
- `recover` of an unfinished move that this mode started.

`patch`, `replace-body`, `register`, `restore` and any path outside the allowed folders return `scope_denied`. In this mode an existing note is never overwritten.

`--scope` can be repeated. Each folder has the form `<active type folder>/agent-feeds[/…]`, for example `04_research/agent-feeds/tech-radar`. Segments are compared exactly, case-sensitively. Paths with `..`, empty segments, symbolic links or outside the vault are rejected. An invalid folder, `--scope` without `--scoped-writer`, `--scoped-writer` without `--scope` or together with `--external-writers-stopped` return `invalid_scope`.

```bash
SCOPE='04_research/agent-feeds/tech-radar'
.venv/bin/knowledge-service --vault-root "$DEMO" --write --scoped-writer --scope "$SCOPE" create \
  --type research --path "$SCOPE/2026-12-09 · Приклад.md" --title 'Приклад' --register \
  --metadata '{"tags":["agent-feeds"]}'
.venv/bin/knowledge-service --vault-root "$DEMO" --write --scoped-writer --scope "$SCOPE" archive \
  --path "$SCOPE/2026-12-09 · Приклад.md" --expected-revision "$REV" \
  --to '09_archive/agent-feeds/tech-radar/2026-12-09 · Приклад.md'
```

A new file is published atomically without overwriting. If Obsidian has just created a file with the same name, the command returns `already_exists` and leaves it untouched. The vault lock, the revision check and the move journal work as in Write Mode. Both the commands and the storage layer check the folder boundary before every file operation.

Machine notes link to each other by file name only, for example `[[2026-12-09 · Приклад]]`. Such a link stays valid after archiving. A full-path link to a machine note blocks its move with `move_link_conflict`.

Manual writes to other parts of the vault still run only in Single Writer mode.

## Archiving and restoring

`archive` moves a registered active note. The default target is `09_archive/<file name>.md`; `--to` lets you give another path in an existing archive folder. `restore` requires an explicit `--to` in a standard folder of the original type, because the YAML 1.0 model does not keep the previous path. The original status is restored from `archived_from_status`. The ID, the original type, `created`, the exact body bytes and unknown safe fields are kept. The service's `delete_note` uses the same archiving flow.

Before a move, the service compares link resolution before and after the proposed path change. Links that keep their target stay valid. The move is blocked if a target could change, an outgoing relative link would break, a link would become ambiguous or a local link cannot be checked. The check covers the visible Markdown files of the configured Knowledge Vault, including documentation and templates as possible sources. Complex fragments, local HTML links and URIs may need a manual review. Backlinks are kept in the source files without rewriting.

On an isolated fixture, archiving and restoring look like this. `REV` is the revision of the active note, and `ARCHIVED_REV` the revision returned by `archive`.

```bash
ARCHIVED='09_archive/Нова ідея.md'
.venv/bin/knowledge-service --vault-root "$DEMO" archive \
  --path "$NOTE" --expected-revision "$REV" --dry-run
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped archive \
  --path "$NOTE" --expected-revision "$REV" --reason 'Завершено'
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped restore \
  --path "$ARCHIVED" --to "$NOTE" --expected-revision "$ARCHIVED_REV"
```

## Journal and recovery

The journal has the canonical location `<knowledge_root.parent.parent>/.pkams-recovery-<SHA-256 of the absolute knowledge_root>`. For writes this directory must be outside the configured Obsidian root and owned by the same user. Access modes are `0700` for the directory and `0600` for records. The journal holds the operation ID, relative paths, SHA-256 revisions and file identities. The note body is stored only in Markdown. Keep the vault root and the journal at their current paths until recovery is complete.

The service syncs the prepared file and a durable intent, publishes the target without overwriting and checks the target bytes and identity. Only then does it remove the original directory entry and sync the source directory. `pending.json` atomically becomes a terminal record `completed-*.json` or `cancelled-*.json`. A current or damaged `pending.json` blocks new mutations.

```bash
.venv/bin/knowledge-service --vault-root "$DEMO" --json recovery-status
.venv/bin/knowledge-service --vault-root "$DEMO" recover --dry-run
.venv/bin/knowledge-service --vault-root "$DEMO" --write --external-writers-stopped recover
```

| State | Recovery action |
| --- | --- |
| `clean` | There is no durable unfinished operation. |
| `cancel_pending` | The source matches and the target is missing. Only the verified temporary file of the operation is removed, and the cancellation is recorded. |
| `complete_move` | The source and the published target match. ID uniqueness and links are checked again before completion. |
| `finalize_move` | The source is already gone and the target matches. Directories are synced and the journal is closed. |
| `manual_review` | There is a mismatch, or data or links cannot be checked. All existing files are kept. |

In the `manual_review` state, keep the available versions and the journal for a manual reconciliation. There is no forced completion command. A repeated `recover` after a terminal result returns `clean`. An interruption before `pending.json` is published may leave hidden preparation files without an unfinished intent; up to that point the knowledge stays in the original file. On `commit_unknown` the CLI shows the operation ID if the intent was prepared.

## Package structure

| Module | Purpose |
| --- | --- |
| `config.py` | Knowledge Vault and Obsidian boundaries, file size and traversal depth limits. |
| `domain.py` | Nine models, statuses, archive rules and read results. |
| `yaml_codec.py` | Frontmatter extraction, YAML restrictions, diagnostics and SHA-256 of the exact bytes. |
| `repository.py` | The read interface and a Linux implementation with directory descriptors. |
| `links.py` | Markdown and wikilink parsing and local target lookup. |
| `audit.py` | The ID catalogue, backlinks and the integrity check. |
| `write_service.py` | Create, Patch, ReplaceBody and Register with schema, ID and new structured link checks. |
| `write_storage.py` | Write mode, the inter-process lock, revision re-check, atomic publishing and the scoped writer boundary. |
| `yaml_writer.py` | Round-trip YAML editing that keeps the unchanged Markdown body. |
| `archive.py` | Archiving, logical deletion, restoring and idempotent recovery. |
| `journal.py` | Intent checksum, the private journal and durable state transitions. |
| `move_links.py` | Comparison of incoming and outgoing links before and after a move. |
| `search.py`, `query_types.py` | Unicode tokenization, filters, ranking, result pages and shared query models. |
| `knowledge_graph.py` | The typed graph, project context, related and isolated notes. |
| `cli.py`, `query_cli.py` | Local commands, parameter conversion and result presentation. |

## Limits of the checks

- Notes without frontmatter or without `schema_version` are read as legacy. A valid active note with `id: ""` is a draft; with an assigned ID it is registered. Archived requires an ID, the original status, dates and a location under `09_archive`. Structure errors give invalid; another string version gives unsupported_version. Known extra fields are checked by type, and unknown simple YAML data is kept in the read result.
- UTF-8, a leading UTF-8 BOM and CRLF are supported. YAML accepts one mapping with string keys. Duplicate keys, anchors, aliases, merge keys, explicit tags, extra YAML documents and unexpanded variables in metadata give an error. An exact date without quotes is read with a warning. The revision is always computed from the original file bytes, including the BOM and line separators.
- Templates, attachments and root service documents count as possible link targets; the note catalogue and the YAML check skip them. Hidden paths, symbolic links, files with several hard links and crossings to another file device are excluded. Local reading relies on a trusted root and a regular Linux file system. Trust in nested bind mounts of the same device is a requirement on the environment.
- Direct and relative local links, unambiguous short wiki names, Markdown reference links, simple headings and blocks are resolved. Backlinks contain the resolved links. Complex fragments may get a warning. Raw HTML links, alternative Obsidian addresses and external URLs are not checked. Markdown is parsed by `markdown-it-py`; no HTML is rendered.
- Individual reads check for file changes. The audit compares the inventory before and after reading and marks detected changes. A tree scan is not a transactional snapshot while another application edits files.

## Tests

```bash
.venv/bin/python -m unittest discover -v
```

The tests use synthetic temporary directories, real competing processes and fault injection. To run straight from a checkout, set `PYTHONPATH=src`. `SIGKILL` is tested at 13 points of a move, including syncing the intent, publishing the target, removing the source and closing the journal. Separate tests interrupt recovery itself and restoring from the archive. This checks process termination; durability on power loss depends on the local file system and device. The scoped writer mode has its own test set: forbidden operations, leaving the folder boundary, archiving with links, the vault lock, a race with an external writer and recovery.

## License

[MIT](LICENSE).
