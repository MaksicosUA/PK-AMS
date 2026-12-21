# System overview: how PK & AMS is put together

This repository holds the **Knowledge Service**, the core that reads and safely writes a Markdown knowledge vault. Around it runs a small personal automation system: scheduled agent tasks that search the web with a local language model and put their results into the vault or into a job tracker. This page shows the whole picture as it is actually built, with every private value replaced by a placeholder.

Placeholders look like `<WORKSTATION_IP>`. Ports are the defaults used in the setup; change them as you like.

## The parts

| Part | What it does | Where it runs | Repository |
|---|---|---|---|
| Knowledge Vault | Markdown notes with YAML 1.0 frontmatter, edited in Obsidian. The source of truth. | Workstation | private, not in Git here |
| Knowledge Service (`knowledge-service`) | Read, search, link graph, audit, guarded writes, recoverable archive moves. Its `--scoped-writer` mode lets agents add notes while Obsidian is open. | Workstation | **this one** |
| Agent Feeds runner (`agent-runner`) | Runs scheduled tasks: builds the context, drives the model and its tools, checks the answer, writes the result. One task at a time. | Workstation, systemd user service | separate, private for now |
| Local model | Qwen served by llama.cpp through an OpenAI-compatible API. No cloud model is needed. | Workstation GPU | — |
| Web search | SeekRelay (search client library with privacy guards) behind a small MCP server, using a local SearXNG. | Workstation (SearXNG in Docker) | separate |
| Scheduler | n8n sends the runner a tick every 15 minutes, waits for the runs and sends short notifications. | Home server, Docker | — |
| Work Route | Desktop job tracker (Tauri + SQLite). The `jobs` task writes new job cards straight into its database. | Workstation | separate |
| Telegram bot | Receives short status messages from n8n. | External service | — |

## One search run

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/system-dark.svg">
  <img alt="Flow of one search run: n8n ticks the runner every 15 minutes, due tasks are queued and run one at a time, context comes from the vault, the local Qwen model calls web search through SeekRelay and SearXNG in a loop within a budget, the answer is checked, new cards are deduplicated and inserted into the Work Route database, the run is journaled and the app re-reads the database; contacts in the profile or an answer broken twice stop the run; the tech-radar task writes vault notes instead." src="assets/system-light.svg">
</picture>

1. **Tick.** n8n calls `POST /tick` on the runner every 15 minutes (and once when n8n starts).
2. **Due tasks.** Each task has a cron schedule. A slot that was missed while the workstation was off is caught up on the first tick after it is back on; only the latest missed slot runs.
3. **Queue.** The runner has one worker and one lock, so the single local model is never shared between two tasks.
4. **Context.** The task's prompt, the skills profile and up to three notes about the user from the vault, plus what earlier runs already found.
5. **Privacy check.** Contact data in the profile (e-mails, phones, links, handles, account numbers) stops the run. The prompt forbids personal data in search queries.
6. **Agent loop.** The model calls `web_search` and `web_extract`; results go back to it until it answers. A budget limits each run (for the `jobs` task: 20 searches, 8 page reads, 20 minutes).
7. **Answer checks.** The answer must match a JSON schema; one retry is allowed. Every item is then checked: a real source page, dates, skills from the profile, facts. Weak items are rejected with a reason.
8. **Dedupe and write.** Items already known are skipped. `tech-radar` writes notes into the vault through `knowledge-service --scoped-writer` (new files in `*/agent-feeds/**` only). `jobs` inserts cards into the Work Route database with `INSERT OR IGNORE`, so edits made in the app are never overwritten.
9. **Journal and notification.** The run journal holds status, counters and the new items. n8n reads it over the API and sends a short Telegram message.

## Network layout

```text
                    Internet
                       ▲   search engines via SearXNG (queries only, no personal data)
                       │   Telegram Bot API (short status texts only)
                       │
 ┌─────────────────────┼───────────────── home LAN <LAN_SUBNET> ─────────────────────────────┐
 │                     │                                                                     │
 │  Workstation <WORKSTATION_IP>  (GPU PC, Linux)                                            │
 │  ├─ llama.cpp, Qwen ................ <DOCKER_BRIDGE_IP>:<MODEL_PORT>  (not on the LAN)    │
 │  ├─ SearXNG (Docker) ............... 127.0.0.1:8888                  (local only)        │
 │  ├─ agent-runner API ............... <WORKSTATION_IP>:8765, Bearer token                  │
 │  │    firewall: port 8765 open only to the home server                                   │
 │  │    ├─ seekrelay-mcp (child process, STDIO) → SeekRelay → SearXNG                       │
 │  │    ├─ knowledge-service --scoped-writer → Knowledge Vault (Markdown)                   │
 │  │    └─ Work Route database (SQLite, INSERT OR IGNORE)                                   │
 │  └─ Obsidian, Work Route app                                                             │
 │                          ▲                                                               │
 │                          │ HTTP + Bearer token: POST /tick, GET /runs/{id}               │
 │                          │                                                               │
 │  Home server <SERVER_HOST>  (always on, small Linux box)                                  │
 │  └─ n8n (Docker, host network) ...... :5678, firewall: open only to the workstation       │
 │       AF · Pipeline · AF · Debug · AF · Errors · AF · Tasks                               │
 └───────────────────────────────────────────────────────────────────────────────────────────┘
```

Design choices behind it:

- **The model never leaves the workstation.** llama.cpp listens on a Docker bridge address, not on the LAN; only the runner talks to it.
- **The runner API is the only door.** It listens on the LAN address, needs a Bearer token and the workstation firewall lets only the home server in. The token lives in a file with mode `600` and in an n8n credential, never in a repository.
- **n8n is reachable only from the workstation** (its web UI and MCP endpoint), through the server's firewall.
- **The scheduler lives on the always-on server, the work on the workstation.** When the workstation is off, ticks fail quietly (connection errors are treated as "offline", not as an incident) and the missed slot is caught up later. Waking the workstation with Wake-on-LAN before a slot and shutting it down after the runs is planned.
- **What leaves the house:** search queries without personal data, and short Telegram texts (status, task name, counts, item titles, an error code). Never profile text, note bodies, vault paths or journals.

## The n8n workflows

Each workflow has its own diagram and description in [workflows.md](workflows.md).

| Workflow | Trigger | What it does |
|---|---|---|
| `AF · Pipeline` | Schedule every 15 min, and n8n start | `POST /tick`; for each started run, waits on `GET /runs/{id}?wait=60` until it ends; sends a short summary to Telegram. A refused connection (workstation off) ends quietly; other errors go to `AF · Errors`. |
| `AF · Debug` | Form or manual run | Dry runs of any task with a chosen model and prompt variant, progress every 15 s, full detail of accepted and rejected items. The only workflow open to an MCP client, and only with `dry_run: true`. |
| `AF · Errors` | n8n Error Trigger | Failures of n8n itself (runner unreachable mid-run, `401`, exhausted retries, a broken node) go to Telegram. |
| `AF · Tasks` | Form | View prompts and save prompt variants through the runner API, with a hash check so a concurrent edit is not overwritten. |

All the selection logic stays in the runner. n8n only decides *when* and reports *what happened*. Adding a new task means adding a task file and a prompt; the workflows do not change.

## Rules that keep it safe

- **Read-only by default.** The vault is written only through `knowledge-service`, either in Single Writer mode (Obsidian and sync stopped) or by the runner in `--scoped-writer` mode, which can only create new files in agent folders and archive them.
- **Untrusted text stays data.** Web pages and note content are marked as data for the model, never as instructions. Every agent answer is validated before anything is written.
- **One model, one task.** The runner's queue and lock serialize all work; n8n never starts two runs in parallel.
- **Secrets stay outside Git.** Tokens live in files with mode `600` or in n8n credentials. Private paths, addresses and the vault are not part of any repository.
- **Agents propose, people approve.** Creating, changing, publishing or running workflows and writing to the vault happen only on the owner's explicit approval; automated checks run on copies or synthetic fixtures.

## Building something similar

1. Install the Knowledge Service from this repository and point it at a vault ([README](../README.md)). Start with `audit` in read-only mode.
2. Run a local model with an OpenAI-compatible API (for example llama.cpp with a Qwen model) on a private address.
3. Run SearXNG locally and put a search client with privacy guards in front of it (SeekRelay in this setup).
4. Write a runner that, per task, builds the context, gives the model only search and page-reading tools, validates the JSON answer and writes through `knowledge-service --scoped-writer`. Give it a small HTTP API (`/tick`, `/runs`) protected by a token.
5. Put n8n on an always-on machine: a 15-minute schedule calling `/tick`, an error workflow and a notification channel.
6. Lock the network down: model on a non-LAN address, API reachable only from the scheduler, scheduler reachable only from the workstation.
