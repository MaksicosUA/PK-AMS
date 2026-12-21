# The n8n workflows

Four n8n workflows connect the scheduler to the Agent Feeds runner. They never decide *what* to search or *whether* an item is good: the runner does that with its own checks. The workflows decide *when* something runs, wait for it, and tell the owner what happened. This page describes each one as it is built, with private values (addresses, chat IDs, credentials) left out. The wider picture is in the [system overview](system-overview.md).

All four talk to the runner's HTTP API with one Bearer-token credential, and send messages through one Telegram bot credential. `AF · Errors` is set as the error workflow of the other three.

| Workflow | Trigger | Writes anything? | Output |
|---|---|---|---|
| [AF · Pipeline](#af--pipeline) | every 15 min, and n8n start | yes, through the runner's normal scheduled runs | Telegram summary per run |
| [AF · Debug](#af--debug) | form, or manual start by an MCP client | never (dry runs only) | full run details in the n8n execution |
| [AF · Tasks](#af--tasks) | form | prompt variants only | form pages and a Telegram note on change |
| [AF · Errors](#af--errors) | n8n error trigger | no | Telegram alert |

## AF · Pipeline

The production schedule. It is the only workflow that leads to real writes: the vault notes of `tech-radar` and the job cards of `jobs`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/wf-pipeline-dark.svg">
  <img alt="AF · Pipeline: every 15 minutes and on n8n start it calls POST /tick; a connection error means the workstation is off and the run ends quietly, any other error goes to AF · Errors; for each started run it long-polls GET /runs/{id} until the run ends, builds a message and sends it to Telegram unless quiet mode skips a successful run, then moves to the next run." src="assets/wf-pipeline-light.svg">
</picture>

**How it works.**

1. **Trigger.** A schedule every 15 minutes, plus an "n8n started" trigger so a restart does not wait for the next quarter hour.
2. **`POST /tick`** (15 s timeout). The runner decides which tasks are due from their cron schedules, queues them and returns the IDs of the runs it started. Tasks run one at a time inside the runner; a slot missed while the workstation was off is caught up now.
3. **Tick failed?** A refused connection or a timeout means the workstation is off or asleep: the execution ends quietly, without an alert, because the runner will catch up later. A DNS error, `401` or `500` is a real problem and goes to `AF · Errors`.
4. **Wait.** For each started run, `GET /runs/{id}?wait=60` long-polls until the status is no longer `queued` or `running`.
5. **Message.** An icon for the status, the task name, the status, "missed slot" for a catch-up, the number of new items and rejected items, up to five titles, and the error code if any. Text is HTML-escaped.
6. **Send it?** Failed and partial runs are always reported. Successful runs are reported unless quiet mode is on.
7. **Telegram**, then the next started run.

**What it gives you:** one short Telegram message per finished run. Ticks that start nothing (no task due, or the run of this slot is already done) send nothing. The whole execution may last up to 1 hour.

## AF · Debug

A workbench for prompts and models. Every run it starts is a dry run: the runner does everything except writing, and keeps the drafts in the run journal.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/wf-debug-dark.svg">
  <img alt="AF · Debug: a two-page form picks the model, the number of rounds and the prompts; an MCP client can start it with all tech-radar prompts instead; a list of at most 10 dry runs alternates the prompts; each run is started with POST /runs dry_run true, refused runs are recorded, progress is polled every 15 seconds, then the full journal is read and summarized; all results end up in the n8n execution." src="assets/wf-debug-light.svg">
</picture>

**How it works.**

1. **Form, page one:** the model (as in the task, or a named model profile) and how many rounds (1–10).
2. **Form, page two:** checkboxes with every task's main prompt and its variants, read from `GET /tasks`.
3. **Run list.** Several prompts alternate per round (A B, then B A) so that time-of-day effects even out. At most 10 runs per execution, because n8n stops an execution after 1 hour.
4. **MCP entry.** A manual trigger lets an MCP client (an AI assistant) start one round of `tech-radar` with the main prompt and all variants, marked `reason: mcp_debug`. It can never turn off `dry_run`.
5. **Start run.** `POST /runs` with `dry_run: true`. A refused request (for example an unknown task or an invalid request) is recorded with its HTTP status and message, and the list goes on.
6. **Progress.** `GET /runs/{id}?wait=15&detail=full` every 15 s shows a progress line: seconds since start, the current step and turn, counts of turns, searches, page reads and tokens, and the last five steps.
7. **Full journal and result.** When the run ends, the full journal is read once and condensed: status, prompt variant and its hash, model, duration, items proposed, accepted and rejected (with reasons), warnings, the search queries, a timeline of steps and the draft notes or cards.

**What it gives you:** a side-by-side record of every dry run in the n8n execution, for comparing prompts and models. Nothing goes to Telegram and nothing is written.

## AF · Tasks

A small editor for task prompts that keeps the production prompts safe.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/wf-tasks-dark.svg">
  <img alt="AF · Tasks: a form picks an action and a prompt from GET /tasks, the prompt is read with its hash; viewing shows the text, editing the main prompt is refused, editing a variant opens a text box; PUT saves it with the hash that was read; a conflict or invalid text shows the user's text to copy; an unchanged text sends no message; a real change sends a Telegram note; a final page explains how to try the variant in AF · Debug." src="assets/wf-tasks-light.svg">
</picture>

**How it works.**

1. **Action:** view a prompt, change a variant, or make a new variant as a copy of any prompt.
2. **Pick a prompt** from the list of every task's `main` prompt and variants. A new variant also gets a name (lowercase letters, digits, dot and hyphen, up to 32 characters).
3. **Read it.** `GET /tasks/{task}/prompts/{name}` returns the text, the file, its size, the SHA-256 and the time of the last change.
4. **Route.** Viewing shows the text on a page. Editing the main prompt is refused: the main prompt is changed only by making a variant, trying it in `AF · Debug`, and then deliberately promoting it outside n8n.
5. **Edit and save.** A large text box filled with the current text. `PUT` sends the text with the SHA-256 that was read (`null` for a new variant). Line endings from the browser are normalized.
6. **Saved?** If the file changed in the meantime, or a variant with that name already exists, the runner answers `409` and nothing is overwritten. Invalid text gets `422` or `400`. In every refusal the page shows the reason and the user's text, so nothing typed is lost.
7. **Telegram** only when the text really changed (task, variant, hash, size), then a final page with the result and how to select the variant in `AF · Debug`.

**What it gives you:** safe prompt editing from a browser. The runner keeps the previous version of every changed variant in its prompt history. Variants are used only in dry runs; the schedule always uses the main prompt.

## AF · Errors

The alarm for failures of n8n itself.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/wf-errors-dark.svg">
  <img alt="AF · Errors: the n8n error trigger fires for a failed production execution, a message with the workflow name, the failed node and up to 300 characters of the error is built and sent to Telegram." src="assets/wf-errors-light.svg">
</picture>

**How it works.** The n8n Error Trigger fires when a production execution of `AF · Pipeline`, `AF · Debug` or `AF · Tasks` fails. The workflow builds a message with the workflow name, the last node that ran and the first 300 characters of the error, and sends it to Telegram.

**What it gives you:** an alert for what the runner cannot report itself: a wrong token (`401`), a broken node, the runner disappearing in the middle of a run, a wrong address. A failed *agent run* is not an n8n failure; `AF · Pipeline` reports it. Manual and MCP executions do not trigger this workflow.

## Who may start what

- An MCP client (an AI assistant) can read the workflows and start only `AF · Debug`, with dry runs.
- Creating, changing, publishing or running any other workflow happens only on the owner's explicit approval.
- Tokens live in n8n credentials and in a file with mode `600` on the workstation, never in a workflow's parameters or in a repository.
