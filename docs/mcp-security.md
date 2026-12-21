# MCP security boundary · Phase 5.1.3

## What the pilot protects

- Access starts from an empty scope. The identity and grants are set by a trusted local launch. Request fields, client messages and Markdown content grant no rights.
- There is no external vault address in the launch schema. The only root is virtual and filled with synthetic data from the code. A path from the client is only a key in the allowed projection. Directory traversal, symbolic links and arbitrary local files are never resolved.
- Before decoding Markdown, the adapter intersects the request with the allowed notes. The index, backlinks, ranking, project membership and the graph are built after this step. Hidden and missing targets get the same answer. Before output, the adapter checks every returned address and identifier against the policy again.
- Allowed edges between visible nodes are published. For traversals, an output edge has both ends in the returned set. Answers contain no raw links, unknown YAML fields, internal diagnostics, names of hidden candidates or service paths.
- The displayed text is synthetic prose prepared in advance. Arbitrary Markdown from a real vault may name hidden data directly. The pilot gives no guarantee of semantic redaction of arbitrary text.
- Write tools, resource URIs, prompts, a shell, execution of client commands and network transports are not registered. Answer content is marked as untrusted data. Sensitive third-party tools and agent actions remain the client's responsibility.
- Linux Landlock ABI 4, inherited by the worker, forbids opening files for writing, creating, deleting, renaming, truncating and TCP bind/connect. If the boundary is unavailable, the launch stops. This is an additional barrier for the tasks of this pilot. It does not replace full OS isolation and does not control all metadata changes, already open descriptors or all socket families. [Landlock](https://docs.kernel.org/userspace-api/landlock.html)

## Limits

| Check | Limit |
| --- | --- |
| Incoming STDIO frame | 32 KiB including the line end, checked before the SDK. A malformed frame closes the session. |
| Rate | Up to 32 incoming frames per sliding second go to the SDK. The next 8 frames in that window are not executed: valid JSON-RPC requests get error `1001` with the same ID, the rest are dropped. The 41st frame in the window closes the session. |
| Unfinished requests | Up to 32 requests before the SDK, regardless of the current rate. A place is freed when the SDK hands an answer to the limited writer or confirms a cancel. An overflow closes the session. |
| Internal scope | Up to 200 generated extra records, up to 256 KiB of Markdown. |
| Page and graph | Up to 25 notes, 75 edges and depth 3. Offset up to 500. |
| Text and context | Up to 4,000 characters of text and snippets. Search also uses the core limits of 4,096 characters and 64 terms. |
| Output | Up to 65,536 bytes per STDIO frame. An intermediate worker result is limited to 23,000 bytes. |
| Execution | One worker and four FIFO waiting places per STDIO process. The total handler budget including waiting is 2 s for `get_note` and 4 s for other tools. The supervisor holds the active slot until clean-up. The worker has its own CPU and address-space limits. |
| Output back-pressure | The regular SDK answer and the rate limiter answer share one writer. A 2 s budget covers waiting for the writer and draining the frame buffer. Exceeding it closes the session. |

The application's regular stderr messages have fixed text. The closing reason names EOF, SIGINT, a malformed or oversized frame, an invalid ID, an exceeded rate or unfinished-request limit, an output refusal or a transport failure. The worker's raw stderr is read and discarded, without buffering or forwarding. The application never logs note text, request identifiers, private paths, input arguments or tracebacks; for paths and tracebacks this guarantee starts at the launch boundary described below. External protocol errors have a fixed message. For `-32022`, the protocol data is limited to the SDK's version list and the canonical date of the requested version; malformed version strings are not echoed. STDIO stdout is reserved for the protocol. In the documented command, the `-I` flag also turns off diagnostics that Python may print during its own start-up because of environment variables.

**SIGINT during start-up.** The package's `__main__.py` installs the signal handler before importing the server. From that moment an interrupted start prints only `pkams-mcp: session closed (interrupted)` and exits with code 0. Before that only CPython runs: interpreter initialization, `runpy` and the package lookup, which the package code cannot control. A SIGINT in that interval may print a Python traceback with absolute installation paths, including in the exception text, or have no effect, in which case the server continues starting. In checks on Linux x86_64 with CPython 3.12.3, a traceback appeared for a signal about 5–14 ms after the process was created; these values depend on the machine and its load. Code 0 after an interrupted start is the same as for a normal exit, so automation needs the diagnostic line to tell them apart. The server does not catch SIGTERM.

The blocking creation of a worker runs in a thread inherited from the Landlock-restricted process. One supervisor slot limits the number of simultaneous starts and reaps. A `timeout` answer may be sent while `Popen` is still running. The supervisor terminates a late process once it gets the handle, before the request is passed on. After EOF or SIGINT the protocol channels close, and the supervisor waits for the clean-up to finish. If an asynchronous start has not returned a handle 250 ms after shutdown begins, it is cancelled. The native call may continue after the cancel, so the server's exit depends on `Popen` returning and on the kernel's ability to end the process. Passing a ready frame has its own back-pressure limit.

## Conditions for the next decision

A local launch trusts the operator and the integrity of the binary environment. Clients trusted to start a process under the same UID can run other programs separately. Access is revoked by restarting with new grants. A live vault needs separate OS boundaries, a model of trusted grants, revision checks and revocation, a contract for cutting off side-channel leaks on real formats, and a new independent decision.
