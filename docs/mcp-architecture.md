# Local Read-only MCP architecture · Phase 5.1.3

The pilot runs over local STDIO. The official MCP Python SDK `mcp==2.3.0` ships as the optional `mcp` extra. The base CLI and core keep their previous dependencies. The stabilization build has version `0.4.3.dev3`; tag v0.4.2 stays the base. [SDK](https://pypi.org/project/mcp/2.3.0/)

```text
Operator → launch parameters → an immutable policy for this process
Client → limited STDIO frames → SDK → typed MCP adapter
 → scope check → FIFO → short-lived read-only worker
 → synthetic vault → AuditVault → NoteCatalog / SearchIndex / KnowledgeGraph
 → result check → structured answer plus compatible JSON in text
```

The adapter implements the access boundary, protocol limits and output representations. The core does YAML validation, link resolution, search, ranking, backlinks and traversal. A built-in repository implements `NoteRepository` over synthetic Markdown bytes in memory. The virtual root `/pkams-virtual/KnowLedgeVault` is used for the core's semantics; it is never opened in the file system.

The launch policy takes the alias `--principal`, exact synthetic names through `--allow-note` and the trusted groups `alpha` or `beta` through `--allow-project`. The groups are defined by the fixture generator, so editing YAML cannot grant new rights. With an empty scope the tool list is empty. To change the scope, the operator stops the process and starts a new one. No data or cache is passed between calls and processes.

If the modern protocol version does not match, the server returns `-32022` with the list of versions the SDK allows. The client can repeat discovery in the same session. The typed answer holds only the supported versions and the requested version in date format. [MCP version negotiation](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)

The deadline starts in the handler, before validation and waiting. One slot serves a request, and four more requests can wait in the FIFO. A cancelled or expired request leaves the queue. When the queue is full, a new call gets `busy` at once. The blocking `Popen` and waiting for the process to end run in an executor. The STDIO loop handles timers, cancellation and protocol frames while the worker starts. A supervisor holds one slot from the start until the channels are closed and the process is reaped. After a cancel or a timeout, a late worker is terminated before it receives the request. The child's stderr is read and discarded in chunks. EOF and SIGINT close the streams, free the queue and start cleaning up the active worker.

Input and output schemas are in the [tool description](mcp-tools.md). The [security boundaries](mcp-security.md) and [checks](mcp-testing.md) apply to this pilot.

## Client launch examples

Set up a separate pilot environment following the [testing instructions](mcp-testing.md). Replace `/absolute/path/to/.venv-mcp/bin/python` with the absolute path of the interpreter that has the extra installed. Keep `-I` and `-B` in the configuration. These blocks are examples for a project and were not applied.

**Claude Code, project `.mcp.json`.** [Claude Code documentation](https://code.claude.com/docs/en/mcp)

```json
{
  "mcpServers": {
    "pkams-synthetic": {
      "type": "stdio",
      "command": "/absolute/path/to/.venv-mcp/bin/python",
      "args": ["-I", "-B", "-m", "knowledge_service.mcp_readonly", "--principal", "claude-pilot", "--allow-project", "alpha"]
    }
  }
}
```

**Codex, project `.codex/config.toml` in a trusted working tree.** [Codex documentation](https://developers.openai.com/codex/mcp)

```toml
[mcp_servers.pkams-synthetic]
command = "/absolute/path/to/.venv-mcp/bin/python"
args = ["-I", "-B", "-m", "knowledge_service.mcp_readonly", "--principal", "codex-pilot", "--allow-project", "alpha"]
tool_timeout_sec = 6
```
