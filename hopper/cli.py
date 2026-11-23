"""`hop`: the Hopper command line."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import sys
import time

from . import __version__, theme
from .client import connect
from .cluster import INSTALL_CMD
from .prompt import render
from .schedule import fmt_local, local_zone_name
from .util import HopperError, ago, default_project, iso, priority_name

STATUS_MARK = {
    "queued": "·", "running": "▶", "needs_input": "?", "waiting": "…",
    "done": "✓", "failed": "✗", "cancelled": "–",
}

SAMPLE_CONFIG = """\
# Hopper config. Every setting is optional; secrets are referenced as "env:NAME".
# db = "~/.local/share/hopper/hopper.db"
# history_days = 30              # finished jobs are trimmed after this (hop gc)
# timezone = "America/Chicago"   # clock times for repeating jobs (default: this machine's zone)

# [queues.default]
# require_evidence = false       # refuse `hop done` without --evidence
# aging_minutes = 30             # waiting jobs gain +1 priority per 30 minutes...
# aging_cap = 20                 # ...up to +20, so low-priority work is never starved

# Tokens for `hop serve`. Scopes: read, produce, work, admin.
# [tokens]
# phone = { secret = "env:HOPPER_TOKEN_PHONE", scopes = ["produce"] }
# laptop-worker = { secret = "env:HOPPER_TOKEN_LAPTOP", scopes = ["work"] }

# Where job outcomes may be delivered (reply_to). Anything not listed is refused.
# [sinks.telegram]
# chats = ["123456789"]           # bot token comes from $HOPPER_TELEGRAM_TOKEN
# [sinks.webhook]
# allow = ["https://example.com/hooks/"]
# [hooks]                         # reply_to = "hook:notify" runs this command
# notify = ["/usr/local/bin/notify-me"]

# Channels: messaging apps for `hop send`, `hop relay`, and reply_to = "telegram:<chat>".
# [channels.telegram]
# token = "env:HOPPER_TELEGRAM_TOKEN"
# allow = ["123456789"]           # your numeric Telegram user id
# [channels.whatsapp]             # Meta WhatsApp Cloud API; needs a public HTTPS webhook
# token = "env:HOPPER_WHATSAPP_TOKEN"
# phone_number_id = "1234567890"
# app_secret = "env:HOPPER_WHATSAPP_APP_SECRET"
# verify_token = "env:HOPPER_WHATSAPP_VERIFY"
# listen = "127.0.0.1:8771"
# allow = ["15551234567"]

# Media job types (transcribe, speak, describe, image) use OpenRouter.
# [media]
# openrouter_key = "env:OPENROUTER_API_KEY"
# image_model = "openai/gpt-5-image-mini"

# `hop relay`: chat with Claude Code over the channels above. See docs/relay.md.
# [relay]
# channels = ["telegram"]
# model = "sonnet"
# warm_minutes = 10
"""


def _default_worker() -> str:
    return os.environ.get("HOPPER_WORKER") or f"{getpass.getuser()}@{socket.gethostname()}"


def _csv(value):
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def _read_text(value: str | None) -> str | None:
    """'-' reads stdin, '@file' reads a file, anything else is taken literally."""
    if value == "-":
        return sys.stdin.read()
    if value and value.startswith("@") and os.path.exists(value[1:]):
        with open(value[1:]) as fh:
            return fh.read()
    return value


def _dump(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _row(job: dict) -> str:
    mark = STATUS_MARK.get(job["status"], "?")
    scheduled = job["status"] == "queued" and (job.get("not_before") or 0) > time.time()
    when = ago(job["not_before"]) if scheduled else ago(job["created_at"])
    owner = f" @{job['lease_owner']}" if job["status"] == "running" else ""
    return (f"{mark} {job['id']}  p{job['priority']:<3} {job['status']:<11} {when:>6}  "
            f"{job['queue']:<10} {job['title'][:70]}{owner}")


def _hms(seconds: float) -> str:
    s = int(round(seconds or 0))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def _tokens(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(n)


def _print_usage(runs: list[dict]) -> None:
    if not runs:
        return
    print("\nUsage:")
    for u in runs:
        parts = [f"attempt {u['attempt'] or '?'}", _hms(u["duration_s"]) if u["duration_s"] is not None else None,
                 f"${u['cost_usd']:.4f}" if u["cost_usd"] is not None else "cost unknown",
                 f"{_tokens(u['input_tokens'] or 0)} in / {_tokens(u['output_tokens'] or 0)} out"
                 if u["input_tokens"] or u["output_tokens"] else None, u["model"]]
        print("  " + " · ".join(p for p in parts if p))


def _print_report(r: dict) -> None:
    rows = r["rows"]
    window = f"since {iso(r['since'])}" if r.get("since") else "all time"
    if not rows:
        print(f"no finished work or recorded usage ({window})")
        return
    head = (f"{r['by']:<22} {'jobs':>5} {'done':>5} {'fail':>5} {'retry':>5} "
            f"{'avg wait':>9} {'run time':>9} {'cost':>9} {'tokens in/out':>15}")
    print(f"Report by {r['by']}, {window}\n")
    print(head)
    print("-" * len(head))
    for g in rows + [{**r["total"], "key": "total"}]:
        if g["key"] == "total":
            print("-" * len(head))
        started = g["started"]
        cost = ("-" if not g["priced_runs"] else
                f"${g['cost_usd']:.2f}" + ("*" if g["priced_runs"] < g["runs"] else ""))
        print(f"{str(g['key'])[:22]:<22} {g['jobs']:>5} {g['done']:>5} {g['failed']:>5} "
              f"{g['retries']:>5} {_hms(g['wait_s'] / started) if started else '-':>9} "
              f"{_hms(g['run_s']):>9} {cost:>9} "
              f"{_tokens(g['input_tokens']) + '/' + _tokens(g['output_tokens']):>15}")
    if any(0 < g["priced_runs"] < g["runs"] for g in rows):
        print("\n* some runs didn't report a cost, so the real figure is higher")


def _print_job(job: dict, events=None) -> None:
    print(f"{job['id']}  [{job['status']}]  {job['title']}")
    print(f"  queue {job['queue']} · priority {job['priority']} ({priority_name(job['priority'])})"
          f" · attempts {job['attempts']}/{job['max_attempts']} · created {ago(job['created_at'])} ago")
    for label, key in (("project", "project"), ("source", "source"), ("reply to", "reply_to"), ("key", "key"),
                       ("parent", "parent_id"), ("held by", "lease_owner")):
        if job.get(key):
            print(f"  {label}: {job[key]}")
    if job.get("requires"):
        print(f"  requires: {', '.join(job['requires'])}")
    if job.get("tags"):
        print(f"  tags: {', '.join(job['tags'])}")
    if job.get("depends_on"):
        print(f"  after: {', '.join(job['depends_on'])}")
    if job.get("not_before"):
        print(f"  not before: {iso(job['not_before'])}")
    if job.get("body"):
        print("\n" + job["body"].rstrip())
    if job.get("done_when"):
        print(f"\nDone when: {job['done_when']}")
    for t in job.get("thread") or []:
        print(f"\n{'Q' if t['kind'] == 'question' else 'A'} ({ago(t['at'])} ago): {t['text']}")
    if job.get("children"):
        print("\nSub-jobs:")
        for c in job["children"]:
            res = (c.get("result") or {}).get("summary") or ""
            print(f"  {STATUS_MARK.get(c['status'], '?')} {c['id']} {c['title']}"
                  + (f": {res[:100]}" if res else ""))
    if job.get("result"):
        r = job["result"]
        print(f"\nResult: {r.get('summary', '')}")
        if r.get("evidence"):
            print(f"Evidence: {r['evidence']}")
        for a in r.get("artifacts") or []:
            print(f"  - {a}")
    if events:
        print("\nHistory:")
        for e in events:
            extra = {k: v for k, v in e.items() if k not in ("at", "kind", "actor")}
            print(f"  {iso(e['at'])} {e['kind']:<16} {e['actor'] or ''}"
                  + (f" {json.dumps(extra)}" if extra else ""))


def _repeat_line(s: dict) -> str:
    state = "" if s["enabled"] else "  [paused]"
    return (f"{s['id']}  {s['spec']:<16} {s['title'][:50]:<50} next {fmt_local(s['next_run_at'], s['tz'])}"
            f"{state}")


def _add_repeating(hop, a) -> int:
    """`hop add ... --every SPEC`: create a repeating job instead of queuing one."""
    clash = [flag for flag, on in (("--at", a.not_before), ("--after", a.after), ("--key", a.key)) if on]
    if clash:
        raise HopperError(f"{clash[0]} can't be combined with --every: a repeating job queues a fresh "
                          "job on each slot and names it by the slot, so a start time, dependencies "
                          "or a custom key don't apply")
    typed = {}
    if a.type:
        from .media import job_input
        typed = {"type": a.type, "input": job_input(a.type, a.title, _read_text(a.body) or "", a.file)}
    from .config import load
    s = hop.repeat_add(title=a.title, body=_read_text(a.body) or "", done_when=a.done_when, **typed,
                       every=a.every, priority=a.priority, queue=a.queue, requires=_csv(a.requires),
                       tags=_csv(a.tags), reply_to=a.reply_to, timeout=a.timeout, max_attempts=a.attempts,
                       project=a.project or default_project(), tz=a.tz or load().timezone or local_zone_name(),
                       source=a.source or os.environ.get("HOPPER_SOURCE") or _default_worker(),
                       allow_overlap=a.overlap, run_now=a.now)
    if a.json:
        _dump(s)
        return 0
    print(f"{s['id']}  repeats {s['spec']} ({s['tz']}), next run {fmt_local(s['next_run_at'], s['tz'])}")
    if s.get("job"):
        print(f"queued now: {s['job']['id']}")
    for w in s.get("warnings", []):
        print(f"warning: {w}", file=sys.stderr)
    return 0


def _repeat_cmd(hop, a) -> int:
    if a.action == "ls":
        items = hop.repeat_list()
        if a.json:
            _dump(items)
        elif not items:
            print("no repeating jobs (create one with: hop add \"title\" --every daily@07:00)")
        else:
            for s in items:
                print(_repeat_line(s))
        return 0
    if a.action == "show":
        s = hop.repeat_show(schedule_id=a.schedule_id)
        if a.json:
            _dump(s)
            return 0
        print(_repeat_line(s))
        print(f"  queue {s['queue']} · priority {s['priority']} ({priority_name(s['priority'])}) · "
              f"zone {s['tz']} · {'may overlap' if s['allow_overlap'] else 'skips a slot while the last run is open'}")
        for label, key in (("project", "project"), ("source", "source"), ("reply to", "reply_to")):
            if s.get(key):
                print(f"  {label}: {s[key]}")
        if s.get("requires"):
            print(f"  requires: {', '.join(s['requires'])}")
        if s.get("tags"):
            print(f"  tags: {', '.join(s['tags'])}")
        print(f"  last run: {fmt_local(s['last_run_at'], s['tz'])}")
        if s.get("body"):
            print("\n" + s["body"].rstrip())
        if s.get("done_when"):
            print(f"\nDone when: {s['done_when']}")
        if s.get("recent_jobs"):
            print("\nRecent jobs:")
            for j in s["recent_jobs"]:
                print(f"  {STATUS_MARK.get(j['status'], '?')} {j['id']}  {j['status']:<11} {ago(j['created_at'])} ago")
        return 0
    if a.action == "run":
        job = hop.repeat_run(schedule_id=a.schedule_id)
        print(f"{job['id']}" + (" (already queued; that slot's job is still open)" if job.get("deduplicated") else ""))
        return 0
    if a.action == "rm":
        hop.repeat_remove(schedule_id=a.schedule_id)
        print(f"removed {a.schedule_id}")
        return 0
    s = hop.repeat_pause(schedule_id=a.schedule_id) if a.action == "pause" else hop.repeat_resume(
        schedule_id=a.schedule_id)
    print(_repeat_line(s))
    return 0


def _done_usage(a) -> dict | None:
    usage = {"cost_usd": a.cost, "input_tokens": a.tokens_in, "output_tokens": a.tokens_out,
             "model": a.model}
    usage = {k: v for k, v in usage.items() if v is not None}
    return usage or None


def _parse_child(spec: str) -> dict:
    title, sep, body = spec.partition("::")
    return {"title": title.strip(), "body": body.strip()} if sep else {"title": spec.strip()}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hop", description="Hopper: a durable priority job queue for AI agents.")
    p.add_argument("--version", action="version", version=f"{theme.heading('hopper')} {__version__}")
    p.add_argument("--db", help="database file (default: config, $HOPPER_DB, or ~/.local/share/hopper)")
    sub = p.add_subparsers(dest="cmd", metavar="command")

    def cmd(name, help_, **kw):
        sp = sub.add_parser(name, help=help_, description=help_, **kw)
        return sp

    def worker_arg(sp):
        sp.add_argument("--worker", default=None, help="your worker name (default: $HOPPER_WORKER or user@host)")

    sp = cmd("init", "create the database and a sample config")

    sp = cmd("setup", "make this device a mainframe (runs the queue) or a client (uses one)")
    setup_sub = sp.add_subparsers(dest="role")
    mf = setup_sub.add_parser("mainframe", help="start a cluster: this device holds the queue and serves the others")
    mf.add_argument("--cluster", default="home", help="a name for the cluster (default: home)")
    mf.add_argument("--host", default="127.0.0.1", help="address to listen on; use one your other devices can reach")
    mf.add_argument("--port", type=int, default=8770)
    mf.add_argument("--advertise", help="the URL clients should use, if it differs from http://HOST:PORT")
    mf.add_argument("--service", action="store_true", help="also install and start it as a background service")
    cl = setup_sub.add_parser("client", help="join a cluster with a join code from `hop invite`")
    cl.add_argument("--join", metavar="CODE", help="the join code the mainframe printed")
    cl.add_argument("--leave", action="store_true", help="leave the cluster and remove the hooks")
    cl.add_argument("--no-agents", action="store_true", help="don't set up Claude Code (hooks, tools, skill)")
    setup_sub.add_parser("agents", help="(re)install Claude Code's hooks, hop tools and skill for the cluster this device joined")
    setup_sub.add_parser("status", help="show what this device is")

    sp = cmd("invite", "mainframe only: create a join code for another device")
    sp.add_argument("device", help="a short name for the device, e.g. laptop")
    sp.add_argument("--scopes", default="work", help="token scopes (default: work)")
    sp.add_argument("--local", action="store_true", help="allow a loopback address (testing on one machine)")

    sp = cmd("pulse", "the Claude Code hook that reports a session to the dashboard (reads the hook JSON on stdin)")

    sp = cmd("add", "queue a job")
    sp.add_argument("title")
    sp.add_argument("-b", "--body", help="instructions ('-' for stdin, @file to read a file)")
    sp.add_argument("-d", "--done-when", help="how the worker knows it's finished")
    sp.add_argument("-p", "--priority", help="urgent|high|normal|low|background|idle or 0-100")
    sp.add_argument("-q", "--queue", default="default")
    sp.add_argument("-r", "--requires", help="capabilities needed, comma-separated (e.g. shell,git)")
    sp.add_argument("-t", "--tags", help="comma-separated tags")
    sp.add_argument("--reply-to", help="where to deliver the outcome, e.g. telegram:<chat>")
    sp.add_argument("--key", help="idempotency key: re-adding while open returns the same job")
    sp.add_argument("--after", help="job ids that must finish first, comma-separated")
    sp.add_argument("--at", dest="not_before", help="earliest start: ISO time, epoch, or +10m")
    sp.add_argument("--timeout", default="15m", help="lease length without a heartbeat (default 15m)")
    sp.add_argument("--attempts", type=int, default=3, help="claims before it's failed (default 3)")
    sp.add_argument("--source", help="who is asking (default: $HOPPER_SOURCE or user@host)")
    sp.add_argument("-P", "--project", help="project this is for, used by `hop report` "
                                            "(default: $HOPPER_PROJECT or the current git repository)")
    sp.add_argument("--type", help="built-in media job: transcribe, speak, describe, image "
                                   "(the title is the prompt/text; --file is the input)")
    sp.add_argument("--file", action="append", default=[], help="input file for a typed job (repeatable)")
    sp.add_argument("--every", metavar="SPEC",
                    help="repeat instead of queuing once: daily@07:00, weekdays@07:00, mon,thu@09:30, "
                         "hourly, or an interval like 15m, 2h, 1d (see `hop repeat`)")
    sp.add_argument("--tz", help="time zone for --every clock times (default: config timezone, else this machine's)")
    sp.add_argument("--now", action="store_true", help="with --every: also queue one job right away")
    sp.add_argument("--overlap", action="store_true",
                    help="with --every: queue a new job even if the last one is still open")
    sp.add_argument("--json", action="store_true")

    sp = cmd("repeat", "manage repeating jobs (create one with `hop add ... --every SPEC`)")
    rep = sp.add_subparsers(dest="action", metavar="action", required=True)
    r = rep.add_parser("ls", help="list repeating jobs")
    r.add_argument("--json", action="store_true")
    r = rep.add_parser("show", help="show one repeating job and its recent runs")
    r.add_argument("schedule_id")
    r.add_argument("--json", action="store_true")
    for name, text in (("pause", "stop queuing jobs until resumed"),
                       ("resume", "start again from the next slot (missed slots are not made up)"),
                       ("rm", "delete it; jobs it already queued stay"),
                       ("run", "queue one job from it now, without moving its schedule")):
        r = rep.add_parser(name, help=text)
        r.add_argument("schedule_id")

    sp = cmd("ls", "list jobs (open ones by default)")
    sp.add_argument("-s", "--status", default="open", help="open, all, or a status (comma-separated)")
    sp.add_argument("-q", "--queue")
    sp.add_argument("-P", "--project")
    sp.add_argument("-t", "--tags")
    sp.add_argument("-n", "--limit", type=int, default=50)
    sp.add_argument("--json", action="store_true")

    sp = cmd("show", "show one job")
    sp.add_argument("job_id")
    sp.add_argument("--history", action="store_true", help="include the event history")
    sp.add_argument("--brief", action="store_true", help="print the brief a worker would get")
    sp.add_argument("--json", action="store_true")

    sp = cmd("claim", "take the most important job you can do")
    worker_arg(sp)
    sp.add_argument("-c", "--caps", help="your capabilities, comma-separated")
    sp.add_argument("-q", "--queues", help="queues to take from (default: default)")
    sp.add_argument("-t", "--tags", help="only jobs with one of these tags")
    sp.add_argument("--min-priority", default=0)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--brief", action="store_true", help="print the brief instead of the summary")

    sp = cmd("heartbeat", "keep your claim alive")
    sp.add_argument("job_id")
    worker_arg(sp)
    sp.add_argument("--progress", help="a note on where you are")
    sp.add_argument("--extend", help="lease length from now (default: the job's timeout)")

    sp = cmd("ping", "show up as present (and say what you're on) without claiming a job")
    worker_arg(sp)
    sp.add_argument("doing", nargs="?", help="one line: what you're working on now")
    sp.add_argument("--kind", default="session", help="session (default) or worker")
    sp.add_argument("--pulse", action="store_true", help="also post it to the live activity feed")
    sp.add_argument("--end", action="store_true", help="leave: remove this entry")

    sp = cmd("done", "complete your job")
    sp.add_argument("job_id")
    worker_arg(sp)
    sp.add_argument("-m", "--summary", required=True, help="what you did or found ('-' for stdin)")
    sp.add_argument("-e", "--evidence", help="what you ran or checked, and what you saw")
    sp.add_argument("-a", "--artifact", action="append", help="a path or link produced (repeatable)")
    sp.add_argument("--cost", type=float, help="what this run cost, in USD")
    sp.add_argument("--tokens-in", type=int, help="input tokens this run used")
    sp.add_argument("--tokens-out", type=int, help="output tokens this run used")
    sp.add_argument("--model", help="model that did the work")

    sp = cmd("fail", "give up on your job")
    sp.add_argument("job_id")
    worker_arg(sp)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--no-retry", action="store_true", help="fail for good instead of re-queuing")

    sp = cmd("release", "hand your job back untouched")
    sp.add_argument("job_id")
    worker_arg(sp)
    sp.add_argument("--reason")

    sp = cmd("ask", "ask the requester a question; the job waits for the answer")
    sp.add_argument("job_id")
    sp.add_argument("question")
    worker_arg(sp)

    sp = cmd("answer", "answer a job's question; it goes back to the queue")
    sp.add_argument("job_id")
    sp.add_argument("text")

    sp = cmd("split", "split your job into sub-jobs; it resumes when they finish")
    sp.add_argument("job_id")
    worker_arg(sp)
    sp.add_argument("--child", action="append", default=[], help='"title :: instructions" (repeatable)')
    sp.add_argument("--child-json", help="a JSON list of child jobs ('-' for stdin, @file)")

    sp = cmd("wait", "park your job until its separately-added children finish")
    sp.add_argument("job_id")
    worker_arg(sp)

    sp = cmd("cancel", "cancel a job and its open sub-jobs")
    sp.add_argument("job_id")
    sp.add_argument("--reason")

    sp = cmd("bump", "change a job's priority")
    sp.add_argument("job_id")
    sp.add_argument("priority")

    sp = cmd("retry", "give a failed or cancelled job a fresh start")
    sp.add_argument("job_id")

    sp = cmd("rm", "delete finished jobs (done, failed, cancelled) and their history")
    sp.add_argument("job_ids", nargs="*", help="job ids; or use the filters below")
    sp.add_argument("-s", "--status", help="remove every job in this status (comma-separated): done, failed, cancelled")
    sp.add_argument("-q", "--queue")
    sp.add_argument("-P", "--project")
    sp.add_argument("-t", "--tags")
    sp.add_argument("--older-than", type=float, metavar="DAYS", help="only jobs finished more than DAYS ago")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask before removing several")

    sp = cmd("workers", "who can run jobs: machine, queues and capabilities")
    sp.add_argument("--json", action="store_true")

    sp = cmd("stats", "queue counts and health")
    sp.add_argument("--json", action="store_true")

    sp = cmd("report", "time and money spent, by project, queue, worker, day or week")
    sp.add_argument("--since", default="7d", help="an age like 7d or 24h, an ISO time, or 'all' (default 7d)")
    sp.add_argument("--until", help="end of the window (default now)")
    sp.add_argument("--by", default="project", choices=["project", "queue", "worker", "day", "week"])
    sp.add_argument("-P", "--project", help="only this project")
    sp.add_argument("-q", "--queue", help="only this queue")
    sp.add_argument("--json", action="store_true")

    sp = cmd("gc", "trim finished jobs older than N days")
    sp.add_argument("--days", type=float)

    cmd("flush", "deliver pending notices now")

    sp = cmd("serve", "serve the queue over HTTP")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8770)
    sp.add_argument("--no-auth", action="store_true", help="skip tokens (localhost only)")
    sp.add_argument("--quiet", action="store_true")

    cmd("mcp", "run the MCP server on stdio (for agent harnesses)")

    sp = cmd("send", "send a message (and files) to a chat through a configured channel")
    sp.add_argument("address", help="channel:chat, e.g. telegram:123456789")
    sp.add_argument("text", nargs="?", default="", help="the message ('-' for stdin)")
    sp.add_argument("--file", action="append", default=[], help="attach a file (repeatable)")

    cmd("relay", "chat with Claude Code from Telegram/WhatsApp (see [relay] in the config)")

    sp = cmd("media-run", "run one claimed media job (used by `hop work --builtin media`)")
    sp.add_argument("job_id")
    worker_arg(sp)

    sp = cmd("work", "run an agent command as a worker")
    sp.add_argument("--exec", dest="command",
                    help="command to run per job; placeholders {prompt_file} {job_id} {title}; "
                         "the brief is also on stdin")
    sp.add_argument("--builtin", choices=["media"],
                    help="run Hopper's own handlers instead of an agent (media: transcribe, speak, "
                         "describe, image)")
    sp.add_argument("--shell", action="store_true", help="run --exec through /bin/sh")
    sp.add_argument("--name", help="worker name (default host-pid)")
    sp.add_argument("-c", "--caps", help="capabilities this worker has, comma-separated")
    sp.add_argument("-q", "--queues", help="queues to take from")
    sp.add_argument("-t", "--tags", help="only jobs with one of these tags")
    sp.add_argument("--slots", type=int, default=1, help="jobs at once (default 1)")
    sp.add_argument("--reserve", type=int, default=0, help="slots kept for urgent work")
    sp.add_argument("--reserve-min-priority", default="high", help="what counts as urgent (default high=70)")
    sp.add_argument("--poll", type=float, default=5.0, help="seconds between claims when idle")
    sp.add_argument("--max-runtime", default="1h", help="stop an agent after this long (default 1h)")
    sp.add_argument("--once", action="store_true", help="do at most one job, then exit")
    sp.add_argument("--log-dir")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except HopperError as exc:
        print(f"{theme.paint('hop:', bold=True, stream=sys.stderr)} {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0


def _setup_guide() -> str:
    h, c, d = theme.heading, theme.cmd, theme.dim
    return f"""A cluster is the group of devices that share one Hopper queue. It has exactly one
mainframe (holds the queue and the dashboard) and any number of clients. One device can be both.

  {h("first device, the mainframe")}
    {c("hop setup mainframe --host <an address your other devices can reach> --service")}
    {d("usually a LAN or VPN address such as a Tailscale IP, not 127.0.0.1")}

  {h("every other device, a client")}
    on the mainframe:   {c("hop invite <name>")}            {d("prints a join code")}
    on the new device:  {c(INSTALL_CMD)}
                        {c("hop setup client --join <code>")}

  {d("check any device with `hop setup status`; undo a client with `hop setup client --leave`.")}
  {d("just one machine? you don't need any of this: `hop init` is enough.")}
"""


def _print_agents(res: dict | None) -> None:
    h, d = theme.heading, theme.dim
    if not res:
        print(f"  {d('Claude Code not set up (--no-agents); run `hop setup agents` later')}")
        return
    print(theme.ok(f"presence hook {d(res['hooks'])}"))
    print(theme.ok(f"skill {d(res['skill'])}"))
    mcp = res["mcp"]
    print(theme.ok(f"hop tools {d(mcp)}") if mcp.startswith("added") else f"  {h('!')} hop tools {d(mcp)}")
    print(f"\n  {h('next')}  fully quit and reopen Claude Code (new sessions only), then ask it: "
          f"{theme.cmd('what is Hopper?')}\n")


def _cluster_cmd(a) -> int:
    from . import client, cluster, mainframe
    if a.cmd == "setup" and a.role == "agents":
        if not cluster.load_role().get("client"):
            raise HopperError("this device hasn't joined a cluster; run `hop setup client --join <code>` first")
        _print_agents(client.install_agents())
        return 0
    if a.cmd == "invite":
        scopes = tuple(x for x in a.scopes.split(",") if x)
        code = mainframe.invite(a.device, scopes, allow_local=a.local)
        h, d = theme.heading, theme.dim
        print(f"\n{theme.ok('join code ready for ' + h(a.device))}  {d('it holds a secret: send it privately, use it once')}\n")
        print("  " + h("on " + a.device))
        for line in theme.columns([("1. install Hopper (needs Python 3.11+)", cluster.INSTALL_CMD),
                                   ("2. join this cluster", "hop setup client --join " + code),
                                   ("3. start a new Claude Code session", "it appears on the dashboard within seconds")],
                                  indent=4, bold_right=(0, 1)):
            print(line)
        print()
        return 0
    if a.role == "mainframe":
        r = mainframe.setup(a.cluster, a.host, a.port, a.advertise, a.service)
        if not r["created"]:
            print(theme.ok(f"already the mainframe of cluster {theme.heading(repr(r['cluster']))} at {r['url']}"))
            return 0
        h, c, d = theme.heading, theme.cmd, theme.dim
        print()
        print(theme.banner(__version__, tagline=f"mainframe of cluster {r['cluster']!r}"))
        print(f"\n{theme.ok('mainframe created, serving at ' + h(r['url']))}")
        print(theme.ok(f"dashboard token {h(r['dashboard_token'])}  {d('shown once; also in ' + cluster.tokens_path())}"))
        print(theme.ok(f"service installed {d(r['service'])}") if r["service"] else
              f"  {d('start it with')} {c('hop serve --host ' + r['host'] + ' --port ' + str(r['port']))} "
              f"{d('or re-run setup with --service')}")
        print(f"\n  {h('next')}\n    1. open {h(r['url'] + '/')} in a browser and paste the dashboard token\n"
              f"    2. add each other device: {c('hop invite <name>')}  {d('e.g. hop invite laptop')}\n")
        return 0
    if a.role == "client":
        if a.leave:
            print("left the cluster" if client.leave() else "this device isn't a client")
            return 0
        code = a.join
        if not code and sys.stdin.isatty():
            print(theme.heading("join a cluster"))
            print(theme.dim("  A join code comes from the cluster's mainframe: on that device run ") + theme.cmd("hop invite <name>"))
            print(theme.dim("  and it prints one that starts with hop1.  Paste it here (or press Enter to cancel)."))
            code = input(theme.yellow("  join code > ")).strip()
        if not code:
            raise HopperError("no join code. Get one on the mainframe with `hop invite <name>`, "
                              "then run: hop setup client --join <code>")
        r = client.join(code, agents=not a.no_agents)
        h, d = theme.heading, theme.dim
        print()
        print(theme.banner(__version__, tagline=f"client of cluster {r['cluster']!r}"))
        print(f"\n{theme.ok('joined ' + h(repr(r['cluster'])) + ' at ' + r['url'] + ' as ' + h(repr(r['name'])))}")
        _print_agents(r["agents"])
        return 0
    role = cluster.load_role()
    if a.role is None:
        print()
        print(theme.banner(__version__, mini=True))
        print()
        print(_setup_guide())
        if role:
            print(theme.heading("this device right now"))
    if not role and a.role == "status":
        print("this device is not part of a cluster yet.\n\n" + _setup_guide())
    if role.get("mainframe"):
        m = role["mainframe"]
        print(f"mainframe of cluster {m['cluster']!r} at {m['url']}")
    if role.get("client"):
        c = role["client"]
        print(f"client of cluster {c['cluster']!r} at {c['url']} as {c['name']!r}" + (" (its own mainframe)" if c.get("self") else ""))
    return 0


def _home() -> int:
    """`hop` on its own: the rabbit and the handful of commands worth knowing."""
    print()
    print(theme.banner(__version__))
    print()
    print("  " + theme.heading("get started"))
    for line in theme.columns([("hop setup", "make this device a mainframe or a client"),
                               ('hop add "title"', "queue a job"), ("hop ls", "see the queue"),
                               ("hop done <id>", "finish a job you claimed")], indent=4):
        print(line)
    from . import cluster
    role = cluster.load_role()
    h, c, d = theme.heading, theme.cmd, theme.dim
    print("\n  " + h("this device"))
    if not role:
        print("    " + d("not connected to a cluster yet. To share a queue and dashboard with your other devices:"))
        print(f"      {d('already have a join code?')}     {c('hop setup client --join <code>')}")
        print(f"      {d('on the main device, get one:')}  {c('hop invite <name>')}   {d('(after hop setup mainframe)')}")
        print(f"      {d('no mainframe yet?')}             {c('hop setup mainframe --host <address>')}   {d('or just hop init for one machine')}")
    else:
        if role.get("mainframe"):
            m = role["mainframe"]
            print(f"    {theme.ok('mainframe of ' + h(repr(m['cluster'])) + ' at ' + m['url'])}   {d('add a device:')} {c('hop invite <name>')}")
        if role.get("client"):
            cl = role["client"]
            print(f"    {theme.ok('client of ' + h(repr(cl['cluster'])) + ' as ' + h(repr(cl['name'])))}   {d('details:')} {c('hop setup status')}")
    print("\n  " + theme.dim("hop --help lists every command; hop <command> -h explains one."))
    return 0


def _run(a) -> int:
    if a.cmd is None:
        return _home()
    if a.cmd == "mcp":
        from .mcp import run
        run()
        return 0

    if a.cmd == "pulse":
        from .client.pulse import run
        return run()
    if a.cmd in ("setup", "invite"):
        return _cluster_cmd(a)

    hop = connect(a.db)
    worker = getattr(a, "worker", None) or _default_worker()

    if a.cmd == "init":
        from .config import _default_config_path
        path = os.environ.get("HOPPER_CONFIG") or _default_config_path()
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(SAMPLE_CONFIG)
            print(theme.ok(f"wrote sample config {theme.dim(path)}"))
        print(theme.ok(f"database ready {theme.dim(hop.db_path)}"))
        return 0

    if a.cmd == "add" and a.every:
        return _add_repeating(hop, a)
    if a.cmd == "add" and (a.tz or a.now or a.overlap):
        raise HopperError("--tz, --now and --overlap only make sense together with --every")

    if a.cmd == "repeat":
        return _repeat_cmd(hop, a)

    if a.cmd == "add":
        typed = {}
        if a.type:
            from .media import job_input
            typed = {"type": a.type, "input": job_input(a.type, a.title, _read_text(a.body) or "", a.file)}
        job = hop.add(title=a.title, body=_read_text(a.body) or "", done_when=a.done_when, **typed,
                      priority=a.priority, queue=a.queue, requires=_csv(a.requires),
                      tags=_csv(a.tags), reply_to=a.reply_to, key=a.key,
                      depends_on=_csv(a.after), not_before=a.not_before, timeout=a.timeout,
                      max_attempts=a.attempts, project=a.project or default_project(),
                      source=a.source or os.environ.get("HOPPER_SOURCE") or _default_worker())
        if a.json:
            _dump(job)
        else:
            note = " (already queued; key matched)" if job.get("deduplicated") else ""
            print(f"{job['id']}{note}")
            for w in job.get("warnings", []):
                print(f"warning: {w}", file=sys.stderr)
        return 0

    if a.cmd == "ls":
        jobs = hop.list(status=a.status, queue=a.queue, tags=_csv(a.tags), limit=a.limit,
                        project=a.project)
        if a.json:
            _dump(jobs)
        elif not jobs:
            print("nothing here" if a.status != "open" else "queue is empty")
        else:
            for j in jobs:
                print(_row(j))
        return 0

    if a.cmd == "show":
        job = hop.show(job_id=a.job_id)
        events = hop.events(job_id=a.job_id) if (a.history or a.brief or a.json) else None
        if a.json:
            job["history"] = events
            job["usage"] = hop.usage(job_id=a.job_id)
            _dump(job)
        elif a.brief:
            print(render(job, events=events))
        else:
            _print_job(job, events if a.history else None)
            _print_usage(hop.usage(job_id=a.job_id))
        return 0

    if a.cmd == "claim":
        job = hop.claim(worker=worker, caps=_csv(a.caps), queues=_csv(a.queues),
                        tags=_csv(a.tags), min_priority=a.min_priority)
        if not job:
            if a.json:
                print("null")
            else:
                print("nothing to claim", file=sys.stderr)
            return 2
        if a.json:
            job["brief"] = render(job, events=hop.events(job_id=job["id"]))
            _dump(job)
        elif a.brief:
            print(render(job, events=hop.events(job_id=job["id"])))
        else:
            print(_row(job))
        return 0

    simple = {
        "heartbeat": lambda: hop.heartbeat(job_id=a.job_id, worker=worker, extend=a.extend,
                                           progress=a.progress),
        "ping": lambda: hop.ping(worker=worker, doing=a.doing, kind=a.kind, pulse=a.pulse, end=a.end),
        "done": lambda: hop.complete(job_id=a.job_id, worker=worker, summary=_read_text(a.summary),
                                     evidence=_read_text(a.evidence), artifacts=a.artifact,
                                     usage=_done_usage(a)),
        "fail": lambda: hop.fail(job_id=a.job_id, worker=worker, reason=a.reason,
                                 retry=not a.no_retry),
        "release": lambda: hop.release(job_id=a.job_id, worker=worker, reason=a.reason),
        "ask": lambda: hop.ask(job_id=a.job_id, worker=worker, question=a.question),
        "answer": lambda: hop.answer(job_id=a.job_id, text=a.text, actor=_default_worker()),
        "wait": lambda: hop.wait(job_id=a.job_id, worker=worker),
        "cancel": lambda: hop.cancel(job_id=a.job_id, reason=a.reason, actor=_default_worker()),
        "bump": lambda: hop.bump(job_id=a.job_id, priority=a.priority, actor=_default_worker()),
        "retry": lambda: hop.retry(job_id=a.job_id, actor=_default_worker()),
    }
    if a.cmd == "rm":
        ids = list(a.job_ids)
        if a.status or a.queue or a.project or a.tags or a.older_than is not None:
            status = a.status or "done,failed,cancelled"
            if set(status.replace(" ", "").split(",")) - {"done", "failed", "cancelled"}:
                print("hop: rm only deletes done, failed or cancelled jobs; cancel open ones first", file=sys.stderr)
                return 2
            cutoff = time.time() - 86400 * a.older_than if a.older_than is not None else None
            ids += [j["id"] for j in hop.list(status=status, queue=a.queue, project=a.project,
                                              tags=a.tags, limit=100000)
                    if cutoff is None or (j.get("finished_at") or 0) < cutoff]
        if not ids:
            print("hop: nothing to remove (give job ids or a filter such as -s failed)", file=sys.stderr)
            return 2
        if len(ids) > 1 and not a.yes and sys.stdin.isatty():
            if input(f"Remove {len(ids)} jobs and their history? [y/N] ").strip().lower() not in ("y", "yes"):
                return 1
        res = hop.remove(job_ids=ids, actor=_default_worker())
        print(f"removed {len(res['removed'])} job(s)")
        for jid, why in res["skipped"].items():
            print(f"  skipped {jid}: {why}")
        return 0 if res["removed"] or not res["skipped"] else 1

    if a.cmd in simple:
        print(_row(simple[a.cmd]()))
        return 0

    if a.cmd == "split":
        children = [_parse_child(c) for c in a.child]
        if a.child_json:
            extra = json.loads(_read_text(a.child_json))
            if not isinstance(extra, list):
                raise HopperError("--child-json must be a JSON list")
            children += extra
        job = hop.split(job_id=a.job_id, worker=worker, children=children)
        print(_row(job))
        for c in job.get("children") or []:
            print(f"  {STATUS_MARK.get(c['status'], '?')} {c['id']} {c['title']}")
        return 0

    if a.cmd == "workers":
        ws = [w for w in hop.workers() if w.get("kind") != "session"]
        if a.json:
            _dump(ws)
            return 0
        if not ws:
            print("no workers have connected yet")
        for w in ws:
            print(f"{w['status']:8} {w['machine']:10} {w['name']:24} queues {','.join(w['queues']) or '-'}"
                  f"  caps {','.join(w['caps']) or '-'}")
        return 0

    if a.cmd == "stats":
        s = hop.stats()
        if a.json:
            _dump(s)
            return 0
        if not s["queues"]:
            print("no jobs yet")
        for q, counts in sorted(s["queues"].items()):
            parts = [f"{n} {st}" for st, n in sorted(counts.items())]
            print(f"{q}: {', '.join(parts)}")
        if s.get("oldest_queued_s") is not None:
            print(f"oldest waiting job: {s['oldest_queued_s'] // 60} min")
        if s.get("outbox_pending") or s.get("outbox_stuck"):
            print(f"notices: {s['outbox_pending']} pending, {s['outbox_stuck']} undeliverable")
        return 0

    if a.cmd == "report":
        r = hop.report(since=None if a.since == "all" else a.since, until=a.until, by=a.by,
                       project=a.project, queue=a.queue)
        if a.json:
            _dump(r)
        else:
            _print_report(r)
        return 0

    if a.cmd == "gc":
        print(f"removed {hop.gc(days=a.days)['removed']} finished job(s)")
        return 0

    if a.cmd == "flush":
        r = hop.flush()
        print(f"sent {r['sent']}, failed {r['failed']}")
        return 1 if r["failed"] else 0

    if a.cmd == "serve":
        if os.environ.get("HOPPER_URL"):
            raise HopperError("hop serve needs a local database; unset HOPPER_URL")
        from .server import serve
        serve(hop, host=a.host, port=a.port, no_auth=a.no_auth, quiet=a.quiet)
        return 0

    if a.cmd == "send":
        from . import channels
        from .config import load
        text = _read_text(a.text) or ""
        if not text.strip() and not a.file:
            raise HopperError("nothing to send: give text or --file")
        channels.send(load(), a.address, text, a.file)
        return 0

    if a.cmd == "relay":
        from .config import load
        from .relay import Relay
        return Relay(load()).run()

    if a.cmd == "media-run":
        from .config import load
        from .media import Media
        job = hop.show(job_id=a.job_id)
        meta = job.get("meta") or {}
        if isinstance(meta, str):
            meta = json.loads(meta or "{}")
        try:
            out = Media(load()).run(meta.get("type", ""), meta.get("input") or {})
        except HopperError as exc:
            hop.fail(job_id=a.job_id, worker=worker, reason=str(exc), retry=False)
            print(f"failed: {exc}", file=sys.stderr)
            return 1
        hop.complete(job_id=a.job_id, worker=worker, summary=out.get("summary") or "done",
                     evidence=f"{meta.get('type')} via {os.path.basename(sys.argv[0])} media",
                     artifacts=out.get("artifacts") or [])
        print(out.get("summary", ""))
        return 0

    if a.cmd == "work":
        from .util import parse_duration
        from .worker import Runner
        if a.builtin == "media":
            from .media import TYPES
            a.command = f"{sys.executable} -m hopper media-run {{job_id}}"
            a.caps = a.caps or ",".join(f"media.{t}" for t in TYPES if t != "video")
        elif not a.command:
            raise HopperError("give --exec COMMAND, or --builtin media")
        runner = Runner(hop, a.command, name=a.name, shell=a.shell, caps=_csv(a.caps),
                        queues=_csv(a.queues), tags=_csv(a.tags), slots=a.slots,
                        reserve=a.reserve, reserve_min_priority=a.reserve_min_priority,
                        poll=a.poll, max_runtime=parse_duration(a.max_runtime), once=a.once,
                        log_dir=a.log_dir)
        return runner.run()

    raise HopperError(f"unknown command {a.cmd}")


if __name__ == "__main__":
    sys.exit(main())
