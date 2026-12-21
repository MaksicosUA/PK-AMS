# MCP tools · Phase 5.1.3

The SDK publishes the JSON Schema of each tool's input and output structures. A successful answer has `structuredContent` and a compatible JSON copy in a text block. The `untrusted_content: true` flag applies to the whole successful result. Metadata is limited to identification, type and state fields. The SHA-256 revision belongs to the allowed synthetic projection.

| Tool | Parameters | Answer |
| --- | --- | --- |
| `get_note` | `path` or `id`, `max_chars` | A safe title, state, revision and limited text. |
| `list_notes` | `limit`, `offset` | A page of visible notes, the total visible count and the next offset. |
| `search_notes` | `query`, `type`, `status`, `tags`, `project`, `limit`, `offset` | Ranked matches and snippets of the allowed text. |
| `get_project_context` | `note`, `depth`, `limit`, `edge_limit`, `edge_offset`, `max_chars` | The project, the roles of visible documents, snippets and edges between the returned documents. |
| `get_related_notes` | `note`, `depth`, `limit`, `edge_limit`, `edge_offset` | Nodes from the chosen note, distances and edges between the returned nodes. |
| `get_backlinks` | `path` or `id`, `limit`, `offset` | A page of allowed incoming edges. |
| `get_knowledge_graph` | Optional `note`, `limit`, `edge_limit`, `edge_offset`, `depth` with a root | A graph of allowed nodes or a limited walk from the root. |

Every tool supports `include_archived`. The archive is available only with `--allow-archived` in the trusted launch and a request with `include_archived: true`. The `note` and `project` parameters take an object with exactly one non-empty `path` or `id`; the other field can be omitted or passed as `null`. A numeric `depth` in the graph requires a `note` object. Both the published schema and the runtime check these dependencies. A path is an exact relative POSIX name. Empty and hidden segments, a backslash, control characters and the characters `%`, `:`, `#`, `?` are rejected. Whether a path or ID belongs to the allowed projection is checked during the request. In all six schemas with an `id` selector, a canonical UUIDv4 of exactly 36 characters, lowercase Latin letters and hyphens, is required. Spaces and line ends are rejected, and so are unknown fields. For integer parameters, send values like `2`: the strict server validation rejects `2.0`, although a generic JSON Schema validator may accept it as an integer. [JSON Schema Draft 2020-12](https://json-schema.org/draft/2020-12/json-schema-validation)

In search, `status` is chosen from the core's list of statuses, including `archived`. A tag may have one optional leading `#`. A tag must be non-empty, without spaces or control characters. The runtime also rejects fully numeric Unicode tags. An empty or blank `query` returns a selection by filters. A text search needs words, at most 64, as defined by the core tokenizer. The schema rejects non-empty ASCII queries without letters or digits; the runtime makes the final check of Unicode classes and tokenizer boundaries.

For example, `get_project_context` can be called with `{"note":{"path":"02_projects/Alpha.md"},"depth":1,"max_chars":500}`. For a read by ID, take a value returned by an allowed `list_notes`.

Tool error codes: `invalid_arguments`, `not_found`, `tool_unavailable`, `busy`, `timeout`, `limit_exceeded` and `unavailable`. A hidden and a missing target give the same `not_found`. A `limit_exceeded` answer suggests a smaller page or context. `busy` means the FIFO is full. Waiting time in the FIFO counts towards the `timeout` budget. Protocol error `1001` occurs separately on a moderate excess of the frame rate and is correlated with the request ID. [MCP Error Codes](https://modelcontextprotocol.io/specification/2026-07-28/basic#error-codes)

Limit values are described in the [security documentation](mcp-security.md).
