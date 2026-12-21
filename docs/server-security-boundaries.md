# Server Security Boundary Design for PK & AMS

**Design for approval before Phase 5 · 4 December 2026**

The initial integration gets read-only access to explicitly allowed notes of one vault. Local Markdown stays the source of truth. The access policy, credentials, root settings and service logs belong to the service operator and are kept outside the vault. The numeric limits below are starting parameters for integration tests. Phase 4.1 implements the stabilization of the local core.

## Authentication, Authorization and Agent Identity

- For a network client, authenticate the request over HTTPS. Accept only an access token from an allowed issuer, issued for the specific resource and integration client. Check the signature or introspection, the audience, the expiry and revocation according to the provider's policy. For delegation from a user, use the authorization code flow with PKCE and a short-lived token. If the check is unavailable, deny access. [OAuth 2.0 Security BCP](https://www.rfc-editor.org/rfc/rfc9700), [OAuth Resource Indicators](https://www.rfc-editor.org/rfc/rfc8707)
- Distinguish the user, the registered client, a service account and a specific agent run. Bind permissions to the verified subject and client. The audit of a delegated request records the subject, the client and the authorizing user. An agent name, request headers and note text can be a description, but the source of identity is trusted authentication.
- The initial local MCP configuration over stdio with a trusted launch binds rights to the OS account, the process settings and the access profile issued by the operator. For a future MCP/HTTP, use the authorization of the chosen protocol version and audience binding. An incoming token is never passed to other services. [MCP Authorization, 2025-11-25 revision](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
- Authorize every call and every retrieved resource. The result is the intersection of the rights of the user or service account, the client's restrictions, the action, the vault and the document scope. With no policy, an expired session or an ambiguous selector there is no permission. Pagination and repeated calls check rights again.

## Read/Write Permissions, Note and Project Access Scopes

| Permission | Allowed operation |
| --- | --- |
| `notes:metadata` | Search and listing of allowed notes with safe fields. Lexical search in the body needs `notes:content`, because the result itself may reveal that a text exists. |
| `notes:content` | Reading Markdown, search snippets and context, only for allowed notes. By default without attachments and archive records. |
| `notes:graph` | Viewing the graph within allowed nodes and field types. Rights to the corresponding notes are required at the same time. |
| `vault:diagnostics` | Limited operator diagnostics. The full audit and recovery status belong to a separate local operator role. |
| `notes:archive:read` | An explicit extension to allowed archived notes. |
| Write, archive and recovery permissions | Reserved until a separate approval. In a read-only deployment the OS process opens the vault read-only. |

A project policy has an explicit list of notes or administered areas outside the vault. YAML `projects`, `related`, tags and graph edges are used for navigation inside an already allowed area; they never grant allowlist membership automatically. For legacy notes an explicit relative path inside the area is allowed. ID registration needs a separate approval.

Allowed notes are determined before building search postings, snippets, ranking, counters, backlinks and context. Candidates of an ambiguous link, diagnostics and counters are also computed within the allowed area. If confirming an ID needs knowledge of the whole vault, a separate trusted component does the global check and returns only a safe result. With an incomplete global scan or a conflict, the action by ID stops without listing hidden owners. A cursor or a snapshot cache is bound to the subject, the vault, the policy version, the request and an expiry. Revoking access makes a previous cache result unavailable for re-reading.

If writes are approved separately, use a specific permission for the operation and object, a re-check of the right at execution time and the core's canonical revision. HTTP `If-Match` applies to a strong ETag of the allowed representation, and the core checks the corresponding SHA-256 of the original. A stale ETag gives HTTP 412. The Write Mode and Single Writer CLI flags are not accepted from an HTTP or MCP client. Writes need a server-side decision, writer isolation, a separate worker and a recovery check. Deleting knowledge stays a logical archiving. [RFC 9110 §13.1.1](https://www.rfc-editor.org/rfc/rfc9110.html#name-if-match)

## Resource Access Policy and Diagnostic Data Exposure

- The operator sets the vault root and the service scope. The transport accepts an ID or a relative path according to the command format. A transport path is normalized and decoded once. The core applies its own path and file protection again.
- Resource URIs have fixed schemes for allowed notes and projects. Access to the general file system, a shell, the recovery journal, configuration, keys and third-party URLs is absent from the tool set. Attachments, external URLs and export to other services need a separate policy and a permission for the specific transfer.
- For a hidden or a missing note the public answer about the object is the same. Rights to the list of tools and resources are filtered into the listing. The graph does not return node names, raw links, fragments or the number of hidden candidates. Nodes outside the scope do not affect the visible degree or search ranking.
- Public diagnostics contain an allowed code, a level and a safe message. A position and an address may be added only for a visible document. Operator diagnostics keep the recovery state and a correlation ID in a protected channel. Private paths, inodes, UIDs, YAML keys of arbitrary origin, tracebacks and incoming tokens stay out of the answer.
- The server fixes a catalogue of allowed resource types and their output fields. Reading a file by `sources`, downloading attachments and HTML rendering are not part of the initial profile.

## Request Size, Timeouts, Concurrency, Rate and Context Limits

| Parameter | Starting limit for load testing |
| --- | --- |
| Input and search | Up to 32 KiB of decoded request. The core limits for a search string stay 4,096 characters and 64 tokens. Limit the stream before decompression too, and turn compression off if it is not needed. Validate sizes before scanning. |
| Read scope | A pilot of up to 1,500 explicitly allowed notes and 64 MiB of total Markdown per snapshot. Apply the existing per-document file limit as well. Reject a large scope as a configuration limit or agree on a smaller one. |
| Execution | 2 s for a point read, 8 s for a heavy read-only request including the queue. Stopping the client's wait must really free the worker. For blocking operations, use an isolated process with CPU and memory limits and a verified termination. For future writes, an expired deadline does not mean a repeated write; the result must mark the unknown state explicitly and say how to check it. |
| Concurrency | Up to two heavy reads per instance, one per principal, a queue of up to four. A separate budget for point reads. Future writes are serialized by one worker per vault under the existing lock and additional writer isolation. |
| Rate | An initial token bucket per principal+client: 30 light and 6 heavy requests per minute, with bursts of 5 and 2. Add an overall instance limit and separate pre-authentication protection. An excess gives a controlled refusal with a retry time, if that is safe. |
| Output and context | Up to 64 KiB of serialized JSON in total, up to 8,000 characters of exported snippets and up to 2,000 tokens for a model with a known tokenizer. If the tokenizer is unknown, use a stricter verified byte budget. The limits cover metadata, edges, candidates and diagnostics. Output ends with a stable cursor and a truncation flag. |

These limits are tested on a typical and a heavy corpus together with CPU, RAM, queue length and cancel time. All adapters use the same policy. The read-only worker has its own minimal account and no general network egress. Rights to deliver data externally or to a model service are approved separately. The full audit is available as a controlled local operator action.

## Prompt Injection Threat Model

Notes, YAML, titles, tags, attachments, URIs, snippets and messages from external sources may contain commands for the agent. Mark them as untrusted data, keep them apart from instructions and add the allowed origin with its revision. Never use the model itself to decide about access. Filters before search, a check before output, no general-purpose tools, a minimal set of OS rights and a block on external transfer limit the consequences of an authorized read of untrusted text.

Test indirect instructions in the body, tags, snippets and diagnostics, attempts to move from reading to writing, to widen the scope on one's own or to send text outside. Synthetic instructions in fixtures must stay plain text. For a future allowed write, a human confirmation through a trusted interface is bound to the action, the target resource, the revision, an expiry and a one-time identifier. An agent's claim of approval creates no permission.

## Error Sanitization and Audit Logging

Fixed external codes cover an invalid format, missing authentication, an unavailable resource, a conflict, an exhausted limit and temporary unavailability. An addressed request to a forbidden note gets the same representation as a missing target. A conflict or an unknown recovery state for an allowed resource returns minimal information. The actual ID owners, diagnostics of hidden documents, validator input and internal tracebacks stay in the closed perimeter or are discarded. An administrative answer contains only allowed fields.

The operator's structured log records the UTC time, a correlation ID, a pseudonymized principal, the authorizing user and agent when present, the action, an opaque identifier of the allowed object, the policy decision, the duration, the number of results and the exit code. Search queries, bodies, snippets, raw links, secrets, tokens and local paths are not logged. By default 30 days of retention are proposed, with separate rights to write and read the log and access control on export. The operator checks a log storage failure and event correlation without revealing confidential data.

## Phase 5 approval criteria

1. One authorization matrix for MCP and HTTP. It covers different subjects, projects, single notes, an old snapshot after access was revoked, forbidden diagnostics and hidden nodes.
2. Contract tests prove the same result for a hidden and a missing note and no side-channel leaks through summaries, scores, edge counts, candidates, errors and the log.
3. Size, cancel, queue, rate and memory checks work under concurrent requests and give limited answers. The pinned dependency set is checked against known advisories.
4. Untrusted-content tests confirm no unauthorized calls, scope widening, writes or external transfer. A real vault is connected only after a repeated independent readiness decision.
