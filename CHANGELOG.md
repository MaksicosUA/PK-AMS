# Knowledge Service changelog

## v0.4.2 · Stable Local Core MVP

- A read-only recovery check is allowed for a nested Knowledge Vault. An unfinished or uncertain state still blocks reads by ID.
- Structured YAML links from an invalid source are marked as rejected. Actual Markdown links stay available separately.
- The catalogue checks that path and ID match, provides read-only maps and separates nested metadata from caller objects.
- The final independent review confirmed that the local core is ready. The full suite has 98 tests. [Release Notes](RELEASE_NOTES.md)

## v0.4.1 · Security & Stabilization

- A fail-closed check of an incomplete ID inventory and a mutation block on duplicates were introduced.
- A recovery check in the audit and protection of existing links on note creation were added. The graph distinguishes a resolved path from the validity of a typed edge.
- Repeated suffix scanning of Markdown headings was removed, the minimum markdown-it-py version was raised and YAML diagnostics were sanitized.
- Numeric tags were made consistent and snippets of late matches in search were fixed. The full suite had 91 tests.

## v0.4.0 · Search & Knowledge Graph

- Deterministic multilingual search, combined filters, relevant snippets and pagination were added.
- A typed graph, project context, related and isolated notes and diagnostics of ambiguous edges were added.
- Five read-only CLI commands with JSON output were added. The full suite had 79 tests.

## v0.3.0 · Archive & Recovery

- Archiving, restoring and logical deletion through the archive were added.
- A move checks the ID, the revision and links. A durable journal provides idempotent recovery and blocks new mutations while an operation is pending.
- Recovery CLI commands and process-interruption tests were added. The full suite had 68 tests.

## v0.2.0 · CRUD & Safe Write

- Creating notes, changing metadata and bodies, UUIDv4 registration, dry run and an explicit Write Mode were added.
- An inter-process lock, an expected SHA-256 revision, atomic publishing and the `CommitUnknown` state were added.
- The full suite had 48 tests.

## v0.1.0 · Read & Audit

- A read-only repository, nine YAML 1.0 models, validation, SHA-256 revisions and an ID catalogue were added.
- Basic link resolution, backlinks and a CLI for reading and auditing were added. The full suite had 24 tests.
