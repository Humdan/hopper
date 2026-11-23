<img src="docs/brand/hopper-icon.svg" width="96" alt="Hopper logo: a yellow geometric rabbit outline">

# Hopper

**A durable priority job queue for AI agents.** Drop work in from anywhere (a chat bot, a
cron job, a person at a shell, another agent); any agent harness takes it out, does it, and
reports back with evidence. One SQLite file, zero dependencies, runs on a Raspberry Pi.

```sh
hop add "Find out why the nightly build fails" -p high -d "root cause + a fix PR"
hop work --caps shell,git --exec "claude -p --output-format json --allowedTools 'Bash(hop:*),Read,Edit,Grep'"
hop report --since 7d     # time and cost by project
```

## Why

Agents are good at doing work and bad at *holding* it. Context windows end, processes
crash, two agents pick up the same task, a "done" turns out to be a guess, and urgent requests
wait behind long background jobs. Hopper keeps the work outside the agent:

- **Durable.** Jobs live in SQLite, not in a context window. Crash mid-job and the lease
  expires; the job goes back to the queue (or is failed after its last attempt).
- **One owner at a time.** Claims are atomic and leased. Tested with many workers racing
  over one file: every job is claimed exactly once.
- **The person waiting comes first.** Strict priority, reserved worker slots for urgent
  work, and aging so low-priority jobs are never starved.
- **Done means done, with evidence.** Completing a job records a summary *and* what was
  checked. A queue can refuse completions without evidence.
- **Built for delegation.** A worker can split a job into child jobs (each with the
  capabilities it needs, in order where it matters); the parent comes back with every
  child's result. A worker can ask the requester a question and move on while it waits.
- **Results go back where the work came from:** Telegram, a webhook, a file, or a hook
  command, through a retrying outbox.
- **No duplicates.** An idempotency key makes re-adding the same job return the open one.
- **Harness-agnostic.** CLI, MCP server, HTTP API and Python library over the same queue.
  Works with Claude Code, Hermes, OpenClaw, or anything that can run a command.

## Install

Python 3.11+ and nothing else.

```sh
pipx install git+https://github.com/Humdan/hopper      # or: pip install git+https://...
hop init                                               # database + commented sample config
```

On one machine that is all you need. To share a queue and a dashboard across several devices, install Hopper on each
one, make one of them the **mainframe** and join the others as **clients** (a device can be both; a cluster has
exactly one mainframe). Run `hop setup` any time for a short explanation:

```sh
hop setup mainframe --cluster home --host <reachable address> --service   # on the mainframe
hop invite laptop                                                          # prints a join code
hop setup client --join <code>                                             # on the laptop
```

Step by step, with prerequisites and troubleshooting: [docs/cluster.md](docs/cluster.md).

## The 60-second tour

```sh
# hand work off
hop add "Summarize yesterday's error logs" -b "Logs are in /var/log/app/" \
        -d "Top 3 errors with counts" -p high --reply-to file:results.jsonl

# see the queue: running first, then what's next
hop ls

# take the most important job this worker can do, and read its brief
hop claim --caps shell --brief

# finish it, with evidence
hop done j_01J... -m "3 errors: A (41), B (12), C (3)" -e "grep -c over app.log: ..."

# or: ask, split, release, fail
hop ask j_01J... "Only production logs, or staging too?"
hop split j_01J... --child "Collect logs :: ..." --child "Analyze :: ..."
```

`hop <command> --help` documents every option.

The CLI wears the Hopper yellow (`#FFD60A`) and the rabbit. Colors follow the usual conventions: set `NO_COLOR=1`
to turn them off, `FORCE_COLOR=1` to keep them when piping; they use truecolor where the terminal supports it and fall
back to 256 and 16 colors. The rabbit is drawn in braille characters, so it needs a UTF-8 terminal.

## Repeating jobs

Add `--every` to `hop add` and the job becomes a template: instead of queuing now, Hopper queues a fresh
ordinary job on every slot. Daily at 7am, a job for whichever worker has the `leds` capability:

```sh
hop add "Lights bright green" -q auto -r leds --every daily@07:00
```

| `--every` | runs |
|---|---|
| `daily@07:00` | every day at 07:00 |
| `weekdays@07:00` | Monday to Friday |
| `mon,thu@09:30` | the days you name (`mon tue wed thu fri sat sun`) |
| `hourly` | at the top of every hour |
| `15m`, `2h`, `1d` | a plain interval |

Clock times are local to the schedule's zone (`--tz America/Chicago`; default: `timezone` in the config, else the
machine's own), and stay put through daylight-saving changes: a 07:00 job is still 07:00. Every job it creates
carries the same fields, a key naming its slot (so one slot never queues twice) and a `from_schedule` entry in
`hop show --history`. If Hopper was down it queues one job when it returns, not a backlog; if the previous run is
still open the slot is skipped (`--overlap` queues it anyway). `--now` also queues one job at creation. The
options that only make sense for a single job (`--at`, `--after`, `--key`) are refused with `--every`.

```sh
hop repeat ls               # id, schedule, title, next run
hop repeat show <id>        # settings and recent runs
hop repeat pause <id>       # and: resume, rm
hop repeat run <id>         # queue one job now; the schedule doesn't move
```

Remote clients and agents get the same through the HTTP API (`repeat_add`, `repeat_list`, `repeat_show`,
`repeat_pause`, `repeat_resume`, `repeat_remove`, `repeat_run`) and the MCP tools `hop_repeat_add`,
`hop_repeat_list`, `hop_repeat_pause`, `hop_repeat_resume`, `hop_repeat_remove`, `hop_repeat_run`. Due jobs are queued
by `hop serve` and whenever a worker claims, so repeats work with or without a server.

## Time and cost

Every job belongs to a **project**: `-P/--project`, or by default `$HOPPER_PROJECT` or the
name of the git repository it was queued from. Sub-jobs inherit it. Every agent run a worker
does is recorded with how long it took and, when the agent reports it, what it cost:

- `claude -p --output-format json` prints its cost and tokens; `hop work` reads them, and
  uses the answer text (not the JSON) as the job's summary.
- Any other agent can write `{"cost_usd": 0.12, "input_tokens": 900, "model": "..."}` to
  `$HOPPER_USAGE_FILE`, or pass `hop done ... --cost 0.12 --tokens-in 900`.

Failed attempts are counted too, because they cost money. Then:

```sh
hop report                      # last 7 days by project: jobs, retries, wait, run time, cost, tokens
hop report --by day --since 30d
hop report --by week -P website --json
```

Spend history is kept when `hop gc` trims old jobs.

## Concepts

| | |
|---|---|
| **Job** | title, instructions, `done_when`, priority 0–100 (`urgent` 100, `high` 70, `normal` 50, `low` 20, `background` 10, `idle` 5), queue, required capabilities, tags, `reply_to`, idempotency key, dependencies, earliest start, attempts, lease timeout |
| **States** | `queued` → `running` → `done`; also `needs_input` (asked a question), `waiting` (split into children), `failed`, `cancelled` |
| **Claim** | the best job a worker can do: highest effective priority, then oldest, with every required capability, dependencies done, start time reached |
| **Lease** | a claim expires without a heartbeat; the job returns to the queue |
| **Brief** | the prompt a worker gets: goal, done-when, the question/answer thread, sub-job results, earlier failed attempts, and how to report back |

The full model is in [docs/design.md](docs/design.md).

## Interfaces

| | |
|---|---|
| `hop` | the CLI above |
| `hop mcp` | MCP server on stdio: `hop_add`, `hop_claim`, `hop_complete`, `hop_split`, `hop_ask`, `hop_report`, … |
| `hop serve` | HTTP API with scoped bearer tokens (`read`, `produce`, `work`, `admin`) |
| `hop work` | runs any agent command as a worker: slots, reserved urgent slots, heartbeats, timeouts |
| `from hopper import Hopper` | the Python library |

Set `HOPPER_URL` and `HOPPER_TOKEN` and the CLI, MCP server and workers talk to a remote
`hop serve` instead of a local file, so many machines can share one queue.

## Dashboard

`hop serve` also serves a live web dashboard at `/`. Open it, paste an API token (a `read` token is
enough to watch; `produce`/`admin` unlock adding, bumping, cancelling, retrying and answering), and you get:

- **Connected workers**: every worker that has claimed, with online / busy / away / offline status, its
  queues and capabilities, the address it connects from, what it is running right now, and its done/failed counts.
- **A real-time job queue**: pushed over server-sent events, so a job appears the moment it is added and moves
  as it is claimed, progresses and finishes. Filter by status, queue, or free text; click a job for its
  instructions, result and evidence, conversation, child jobs, per-run cost and full timeline.
- **Live activity**, per-queue status bars, 24-hour throughput, 7-day spend, and who is adding work.

The page itself carries no data and no secrets: everything comes over the API with your bearer token, which
the browser keeps in local storage. The same snapshot is available as `GET /v1/overview` (and the stream
as `GET /v1/stream`) for your own tooling.

## Chat apps, media and the relay

Optional, off unless configured ([docs/channels.md](docs/channels.md)):

- **Channels:** Telegram and WhatsApp behind one interface with allowlists.
  `hop send telegram:<chat> "text" --file chart.png`, and jobs can reply to a chat.
- **Media job types:** `transcribe`, `speak`, `describe` and `image` run through
  `hop work --builtin media` with an OpenRouter key: `hop add --type image "a fox at dusk"`.
- **`hop relay`:** talk to Claude Code from your phone. A tiny always-on process keeps
  Claude warm while you chat (about a second per reply) and lets it exit when you stop;
  permission prompts come to the chat as yes/no, voice notes are transcribed, and a
  fallback model answers if Claude can't. For your own use on your own machine.

## Integrations

- [Claude Code](integrations/claude-code/README.md)
- [Hermes Agent](integrations/hermes/README.md)
- [OpenClaw](integrations/openclaw/README.md)
- [A skill that teaches any agent the protocol](hopper/client/SKILL.md)
- [systemd units](examples/systemd/)

## Security

- `hop serve` binds `127.0.0.1` by default and refuses to run unauthenticated on any other
  address. Tokens are scoped, and a token can only act as its own workers.
- A job's `reply_to` can't make Hopper do arbitrary things: Telegram chats and webhook URLs
  must be allow-listed, files stay inside one directory, and hooks are commands named in
  *your* config, never in the job.
- Secrets never go in the config file: write `secret = "env:NAME"` and keep the value in the
  environment.

## Status

v0.3 adds projects, per-run time and cost tracking, and `hop report`. v0.2 adds channels
(Telegram, WhatsApp), media job types and `hop relay`. v0.1: the core model, CLI, MCP, HTTP and runner are complete and tested (`python -m
unittest discover -s tests -t .`). Repeating jobs (`--every`) are built in. Next: a Postgres backend for large deployments.

MIT licensed.
