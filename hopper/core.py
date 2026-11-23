"""The queue itself: a SQLite-backed store with atomic, leased claims.

Every public method is one short transaction. Writes use BEGIN IMMEDIATE so concurrent
workers serialize on the write lock instead of racing, and WAL mode lets readers
continue meanwhile. See docs/design.md for the model.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
from contextlib import contextmanager

from . import schedule as sched
from . import sinks
from .config import Config, load as load_config
from .util import (ALL_STATES, OPEN_STATES, TERMINAL_STATES, HopperError, alert, new_id, now,
                   parse_duration, parse_priority, parse_since, parse_when)

SCHEMA_VERSION = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id            TEXT PRIMARY KEY,
  queue         TEXT NOT NULL DEFAULT 'default',
  title         TEXT NOT NULL,
  body          TEXT NOT NULL DEFAULT '',
  done_when     TEXT,
  priority      INTEGER NOT NULL DEFAULT 50,
  status        TEXT NOT NULL DEFAULT 'queued',
  requires      TEXT NOT NULL DEFAULT '[]',
  tags          TEXT NOT NULL DEFAULT '[]',
  source        TEXT,
  reply_to      TEXT,
  key           TEXT,
  parent_id     TEXT,
  not_before    REAL,
  max_attempts  INTEGER NOT NULL DEFAULT 3,
  attempts      INTEGER NOT NULL DEFAULT 0,
  timeout       REAL NOT NULL DEFAULT 900,
  lease_owner   TEXT,
  lease_expires REAL,
  created_at    REAL NOT NULL,
  updated_at    REAL NOT NULL,
  started_at    REAL,
  finished_at   REAL,
  result        TEXT,
  thread        TEXT NOT NULL DEFAULT '[]',
  meta          TEXT NOT NULL DEFAULT '{}',
  project       TEXT
);
CREATE INDEX IF NOT EXISTS jobs_pick ON jobs(status, queue, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS jobs_parent ON jobs(parent_id);
CREATE INDEX IF NOT EXISTS jobs_lease ON jobs(lease_expires) WHERE status = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS jobs_key_open ON jobs(queue, key)
  WHERE key IS NOT NULL AND status IN ('queued','running','needs_input','waiting');

CREATE TABLE IF NOT EXISTS deps (
  job_id     TEXT NOT NULL,
  depends_on TEXT NOT NULL,
  PRIMARY KEY (job_id, depends_on)
);
CREATE INDEX IF NOT EXISTS deps_rev ON deps(depends_on);

CREATE TABLE IF NOT EXISTS events (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  at     REAL NOT NULL,
  kind   TEXT NOT NULL,
  actor  TEXT,
  data   TEXT
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);

-- One row per agent run (attempt): what it cost and how long it took. Project and queue
-- are copied in so spend history survives `gc` trimming the job itself.
CREATE TABLE IF NOT EXISTS usage (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id             TEXT NOT NULL,
  at                 REAL NOT NULL,
  worker             TEXT,
  project            TEXT,
  queue              TEXT,
  attempt            INTEGER,
  duration_s         REAL,
  cost_usd           REAL,
  input_tokens       INTEGER,
  output_tokens      INTEGER,
  cache_read_tokens  INTEGER,
  cache_write_tokens INTEGER,
  model              TEXT
);
CREATE INDEX IF NOT EXISTS usage_at ON usage(at);
CREATE INDEX IF NOT EXISTS usage_job ON usage(job_id);

CREATE TABLE IF NOT EXISTS outbox (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id       TEXT NOT NULL,
  target       TEXT NOT NULL,
  payload      TEXT NOT NULL,
  attempts     INTEGER NOT NULL DEFAULT 0,
  next_at      REAL NOT NULL,
  delivered_at REAL,
  last_error   TEXT
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(next_at) WHERE delivered_at IS NULL;

-- Presence: every worker (a `hop work` process, a remote agent, a person at a shell) shows up here
-- the first time it claims, and its row is refreshed on every claim and heartbeat.
CREATE TABLE IF NOT EXISTS workers (
  name         TEXT PRIMARY KEY,
  caps         TEXT NOT NULL DEFAULT '[]',
  queues       TEXT NOT NULL DEFAULT '[]',
  addr         TEXT,
  first_seen   REAL NOT NULL,
  last_seen    REAL NOT NULL,
  last_job     TEXT,
  jobs_claimed INTEGER NOT NULL DEFAULT 0,
  jobs_done    INTEGER NOT NULL DEFAULT 0,
  jobs_failed  INTEGER NOT NULL DEFAULT 0
);

-- Pulses: what sessions and other non-queue agents report doing (ping), newest kept, oldest trimmed.
CREATE TABLE IF NOT EXISTS pulses (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  at     REAL NOT NULL,
  worker TEXT NOT NULL,
  text   TEXT NOT NULL
);

-- Repeating jobs: each row turns into one ordinary job whenever next_run_at comes due.
CREATE TABLE IF NOT EXISTS schedules (
  id            TEXT PRIMARY KEY,
  spec          TEXT NOT NULL,
  title         TEXT NOT NULL,
  body          TEXT NOT NULL DEFAULT '',
  done_when     TEXT,
  queue         TEXT NOT NULL DEFAULT 'default',
  priority      INTEGER NOT NULL DEFAULT 50,
  requires      TEXT NOT NULL DEFAULT '[]',
  tags          TEXT NOT NULL DEFAULT '[]',
  project       TEXT,
  source        TEXT,
  reply_to      TEXT,
  timeout       REAL NOT NULL DEFAULT 900,
  max_attempts  INTEGER NOT NULL DEFAULT 3,
  tz            TEXT NOT NULL,
  enabled       INTEGER NOT NULL DEFAULT 1,
  allow_overlap INTEGER NOT NULL DEFAULT 0,
  meta          TEXT NOT NULL DEFAULT '{}',
  last_run_at   REAL,
  next_run_at   REAL,
  created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(next_run_at) WHERE enabled = 1;

CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

_JSON_FIELDS = ("requires", "tags", "result", "thread", "meta")
_OUTBOX_GIVE_UP = 10  # delivery attempts before a notice is left for inspection

USAGE_NUMBERS = ("duration_s", "cost_usd", "input_tokens", "output_tokens",
                 "cache_read_tokens", "cache_write_tokens")
REPORT_BY = ("project", "queue", "worker", "day", "week")


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for f in _JSON_FIELDS:
        if f in d and d[f] is not None:
            d[f] = json.loads(d[f])
    return d


def _list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [v for v in (s.strip() for s in value.split(",")) if v]
    return sorted({str(v) for v in value})


class Hopper:
    """A local Hopper: opens (and creates) the SQLite database directly."""

    def __init__(self, db: str | None = None, config: Config | None = None):
        self.cfg = config or load_config()
        self.db_path = db or self.cfg.db
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._db = sqlite3.connect(self.db_path, timeout=30, isolation_level=None,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SCHEMA)
        self._migrate()
        self._db.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('schema', ?)",
                         (str(SCHEMA_VERSION),))

    def _migrate(self) -> None:
        """Bring a database made by an older Hopper up to date, in place."""
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(jobs)")}
        if "project" not in cols:   # v1 -> v2
            self._db.execute("ALTER TABLE jobs ADD COLUMN project TEXT")
        self._db.execute("CREATE INDEX IF NOT EXISTS jobs_project ON jobs(project)")
        wcols = {r[1] for r in self._db.execute("PRAGMA table_info(workers)")}
        if "kind" not in wcols:   # v3 -> v4: sessions that ping instead of claiming
            self._db.execute("ALTER TABLE workers ADD COLUMN kind TEXT NOT NULL DEFAULT 'worker'")
            self._db.execute("ALTER TABLE workers ADD COLUMN doing TEXT")
            self._db.execute("ALTER TABLE workers ADD COLUMN doing_at REAL")
        self._db.execute("UPDATE meta SET v = ? WHERE k = 'schema' AND CAST(v AS INTEGER) < ?",
                         (str(SCHEMA_VERSION), SCHEMA_VERSION))

    def close(self) -> None:
        self._db.close()

    # ── plumbing ───────────────────────────────────────────────────────────────

    @contextmanager
    def _tx(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")

    def _event(self, db, job_id: str, kind: str, actor: str | None = None, **data) -> None:
        db.execute("INSERT INTO events(job_id, at, kind, actor, data) VALUES (?,?,?,?,?)",
                   (job_id, now(), kind, actor, json.dumps(data) if data else None))

    def _get(self, db, job_id: str) -> dict:
        job = _row(db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        if job is None:
            raise HopperError(f"no job {job_id}")
        return job

    def _owned(self, db, job_id: str, worker: str) -> dict:
        job = self._get(db, job_id)
        if job["status"] != "running":
            raise HopperError(f"{job_id} is {job['status']}, not running")
        if job["lease_owner"] != worker:
            raise HopperError(f"{job_id} is held by {job['lease_owner']}, not {worker}")
        return job

    def _set(self, db, job_id: str, **fields) -> None:
        fields["updated_at"] = now()
        for f in _JSON_FIELDS:
            if f in fields and fields[f] is not None and not isinstance(fields[f], str):
                fields[f] = json.dumps(fields[f])
        cols = ", ".join(f"{k} = ?" for k in fields)
        db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))

    def _seen(self, db, worker: str, *, caps=None, queues=None, addr: str | None = None,
              claimed: str | None = None, done: int = 0, failed: int = 0) -> None:
        """Record that a worker was just heard from (presence + its counters)."""
        t = now()
        db.execute(
            "INSERT INTO workers(name, caps, queues, addr, first_seen, last_seen, last_job, jobs_claimed, "
            "jobs_done, jobs_failed) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET last_seen = excluded.last_seen, "
            "caps = CASE WHEN ? THEN excluded.caps ELSE caps END, "
            "queues = CASE WHEN ? THEN excluded.queues ELSE queues END, "
            "addr = COALESCE(excluded.addr, addr), "
            "last_job = COALESCE(excluded.last_job, last_job), "
            "jobs_claimed = jobs_claimed + excluded.jobs_claimed, "
            "jobs_done = jobs_done + excluded.jobs_done, jobs_failed = jobs_failed + excluded.jobs_failed",
            (worker, json.dumps(_list(caps)), json.dumps(_list(queues)), addr, t, t, claimed,
             1 if claimed else 0, done, failed, caps is not None, queues is not None))

    def note_worker(self, worker: str, addr: str | None = None) -> None:
        """Remember where a worker connects from (called by `hop serve`)."""
        with self._tx() as db:
            self._seen(db, worker, addr=addr)

    PULSE_KEEP = 300

    def ping(self, worker: str, doing: str | None = None, kind: str = "session", caps=None, queues=None,
             addr: str | None = None, pulse: bool = False, end: bool = False) -> dict:
        """Presence for agents that never claim a job: an interactive session, a kanban task, a script.

        `doing` is the one-line "what I'm on now"; `pulse` also writes it to the live activity feed;
        `end` removes the entry (the session closed)."""
        if not worker:
            raise HopperError("ping needs a worker name")
        doing = (str(doing).strip()[:200] or None) if doing is not None else None
        with self._tx() as db:
            if end:
                db.execute("DELETE FROM workers WHERE name = ?", (worker,))
                return {"worker": worker, "ended": True}
            self._seen(db, worker, caps=caps, queues=queues, addr=addr)
            db.execute("UPDATE workers SET kind = ?, doing = COALESCE(?, doing), "
                       "doing_at = CASE WHEN ? IS NULL THEN doing_at ELSE ? END WHERE name = ?",
                       (str(kind)[:20], doing, doing, now(), worker))
            if pulse and doing:
                db.execute("INSERT INTO pulses(at, worker, text) VALUES (?,?,?)", (now(), worker, doing))
                db.execute("DELETE FROM pulses WHERE id <= (SELECT MAX(id) FROM pulses) - ?", (self.PULSE_KEEP,))
        return {"worker": worker, "seen": True}

    def _notify(self, db, job: dict, event: str, text: str | None = None,
                artifacts=None) -> None:
        if not job.get("reply_to"):
            return
        notice = {
            "event": event,
            "at": now(),
            "text": text,
            "job": {k: job.get(k) for k in ("id", "queue", "title", "priority", "source", "status")},
        }
        if artifacts:   # files a chat sink can attach (generated images, voice notes)
            notice["artifacts"] = list(artifacts)
        db.execute("INSERT INTO outbox(job_id, target, payload, next_at) VALUES (?,?,?,?)",
                   (job["id"], job["reply_to"], json.dumps(notice), now()))

    def _finish(self, db, job: dict, status: str, actor: str, *, result=None,
                reason: str | None = None) -> None:
        """Move a job to a terminal state and ripple the consequences."""
        self._set(db, job["id"], status=status, finished_at=now(), lease_owner=None,
                  lease_expires=None, **({"result": result} if result is not None else {}))
        self._event(db, job["id"], status, actor, **({"reason": reason} if reason else {}))
        job = self._get(db, job["id"])
        text = (result or {}).get("summary") if status == "done" else reason
        self._notify(db, job, status, text, (result or {}).get("artifacts") if status == "done" else None)

        if status in ("failed", "cancelled"):
            # Dependents can never run now; fail them with a clear reason.
            for (dep_id,) in db.execute(
                    "SELECT d.job_id FROM deps d JOIN jobs j ON j.id = d.job_id "
                    "WHERE d.depends_on = ? AND j.status IN ('queued','needs_input')",
                    (job["id"],)).fetchall():
                self._finish(db, self._get(db, dep_id), "failed", "hopper",
                             reason=f"dependency {job['id']} {status}")
            if status == "cancelled":
                for (child_id,) in db.execute(
                        "SELECT id FROM jobs WHERE parent_id = ? AND status IN "
                        "('queued','running','needs_input','waiting')", (job["id"],)).fetchall():
                    self._finish(db, self._get(db, child_id), "cancelled", actor,
                                 reason=f"parent {job['id']} cancelled")

        if job.get("parent_id"):
            self._maybe_resume_parent(db, job["parent_id"])

    def _maybe_resume_parent(self, db, parent_id: str) -> None:
        parent = _row(db.execute("SELECT * FROM jobs WHERE id = ?", (parent_id,)).fetchone())
        if not parent or parent["status"] != "waiting":
            return
        (open_children,) = db.execute(
            "SELECT COUNT(*) FROM jobs WHERE parent_id = ? AND status IN "
            "('queued','running','needs_input','waiting')", (parent_id,)).fetchone()
        if open_children == 0:
            self._set(db, parent_id, status="queued")
            self._event(db, parent_id, "resumed", "hopper", reason="all children finished")

    def _reap(self, db) -> int:
        """Expired leases: back to the queue, or dead if out of attempts."""
        expired = db.execute(
            "SELECT * FROM jobs WHERE status = 'running' AND lease_expires < ?", (now(),)).fetchall()
        for r in expired:
            job = _row(r)
            if job["attempts"] >= job["max_attempts"]:
                self._finish(db, job, "failed", "hopper",
                             reason=f"lease expired on attempt {job['attempts']}/{job['max_attempts']}"
                                    f" (last worker {job['lease_owner']})")
            else:
                self._set(db, job["id"], status="queued", lease_owner=None, lease_expires=None)
                self._event(db, job["id"], "lease_expired", "hopper", worker=job["lease_owner"])
        return len(expired)

    # ── producing ──────────────────────────────────────────────────────────────

    def add(self, title: str, body: str = "", *, queue: str = "default", priority=None,
            requires=None, tags=None, source: str | None = None, reply_to: str | None = None,
            key: str | None = None, parent_id: str | None = None, depends_on=None,
            not_before=None, max_attempts: int = 3, timeout="15m",
            done_when: str | None = None, meta: dict | None = None,
            actor: str | None = None, type: str | None = None, input: dict | None = None,
            project: str | None = None) -> dict:
        """Queue a job. With a key that matches an open job, returns that job instead.

        `type` makes it a built-in media job (transcribe, speak, describe, image, video) with
        `input` as its arguments; it then requires the capability "media.<type>".
        `project` groups jobs for `report`; sub-jobs inherit their parent's."""
        if type:
            from .media import TYPES
            if type not in TYPES:
                raise HopperError(f"unknown job type {type!r}; known: {', '.join(TYPES)}")
            meta = {**(meta or {}), "type": type, "input": input or {}}
            requires = sorted(set(_list(requires)) | {f"media.{type}"})
        with self._tx() as db:
            job = self._insert(db, title, body, queue=queue, priority=priority,
                               requires=requires, tags=tags, source=source, reply_to=reply_to,
                               key=key, parent_id=parent_id, depends_on=depends_on,
                               not_before=not_before, max_attempts=max_attempts,
                               timeout=timeout, done_when=done_when, meta=meta, actor=actor,
                               project=project)
        if not job.get("deduplicated"):
            why = self.unserved(job["queue"], job["requires"])
            if why:
                job["warnings"] = [why]
        return job

    def _insert(self, db, title: str, body: str = "", *, queue: str = "default", priority=None,
                requires=None, tags=None, source=None, reply_to=None, key=None,
                parent_id=None, depends_on=None, not_before=None, max_attempts: int = 3,
                timeout="15m", done_when=None, meta=None, actor=None, project=None) -> dict:
        title = (title or "").strip()
        if not title:
            raise HopperError("a job needs a title")
        if int(max_attempts) < 1:
            raise HopperError("max_attempts must be at least 1")
        timeout_s = parse_duration(timeout)
        if timeout_s < 5:
            raise HopperError("timeout must be at least 5 seconds")
        reply_to = sinks.validate(reply_to, self.cfg)
        deps = _list(depends_on)
        ts = now()
        if parent_id:
            parent = self._get(db, parent_id)
            queue = queue if queue != "default" else parent["queue"]
            if priority is None:
                priority = parent["priority"]
            if not project:
                project = parent.get("project")
        project = (project or "").strip() or None
        prio = parse_priority(priority)
        if key:
            existing = db.execute(
                "SELECT id FROM jobs WHERE queue = ? AND key = ? AND status IN "
                "('queued','running','needs_input','waiting')", (queue, key)).fetchone()
            if existing:
                job = self._get(db, existing[0])
                job["deduplicated"] = True
                return job
        for d in deps:
            self._get(db, d)  # every dependency must exist
        job_id = new_id()
        db.execute(
            "INSERT INTO jobs(id, queue, title, body, done_when, priority, requires, tags,"
            " source, reply_to, key, parent_id, not_before, max_attempts, timeout,"
            " created_at, updated_at, meta, project)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, queue, title, body or "", done_when, prio, json.dumps(_list(requires)),
             json.dumps(_list(tags)), source, reply_to, key, parent_id,
             parse_when(not_before), int(max_attempts), timeout_s, ts, ts, json.dumps(meta or {}),
             project))
        for d in deps:
            db.execute("INSERT INTO deps(job_id, depends_on) VALUES (?,?)", (job_id, d))
        self._event(db, job_id, "added", actor or source, priority=prio)
        return self._get(db, job_id)

    def cancel(self, job_id: str, reason: str | None = None, actor: str | None = None) -> dict:
        with self._tx() as db:
            job = self._get(db, job_id)
            if job["status"] in TERMINAL_STATES:
                raise HopperError(f"{job_id} is already {job['status']}")
            self._finish(db, job, "cancelled", actor or "user", reason=reason or "cancelled")
            return self._get(db, job_id)

    def remove(self, job_ids, actor: str | None = None) -> dict:
        """Delete finished jobs (done, failed or cancelled) and their history, one or many at once.

        Open jobs are skipped, not deleted: cancel them first. So are jobs that still have open
        sub-jobs. Usage records stay, so cost totals don't change. Returns the ids removed and,
        for every id skipped, why.
        """
        ids = list(dict.fromkeys(_list(job_ids)))
        if not ids:
            raise HopperError("remove needs at least one job id")
        removed, skipped = [], {}
        with self._tx() as db:
            for jid in ids:
                row = db.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()
                if row is None:
                    skipped[jid] = "no such job"
                elif row[0] not in TERMINAL_STATES:
                    skipped[jid] = f"is {row[0]}; cancel it first"
                elif db.execute("SELECT 1 FROM jobs WHERE parent_id = ? AND status IN "
                                f"({','.join('?' * len(OPEN_STATES))}) LIMIT 1",
                                (jid, *OPEN_STATES)).fetchone():
                    skipped[jid] = "has open sub-jobs"
                else:
                    removed.append(jid)
            for chunk in (removed[i:i + 500] for i in range(0, len(removed), 500)):
                marks = ",".join("?" * len(chunk))
                db.execute(f"DELETE FROM events WHERE job_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM deps WHERE job_id IN ({marks}) OR depends_on IN ({marks})",
                           chunk + chunk)
                db.execute(f"DELETE FROM outbox WHERE job_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM jobs WHERE id IN ({marks})", chunk)
        return {"removed": removed, "skipped": skipped}

    def bump(self, job_id: str, priority, actor: str | None = None) -> dict:
        prio = parse_priority(priority)
        with self._tx() as db:
            job = self._get(db, job_id)
            if job["status"] in TERMINAL_STATES:
                raise HopperError(f"{job_id} is {job['status']}")
            self._set(db, job_id, priority=prio)
            self._event(db, job_id, "bumped", actor, frm=job["priority"], to=prio)
            return self._get(db, job_id)

    def answer(self, job_id: str, text: str, actor: str | None = None) -> dict:
        with self._tx() as db:
            job = self._get(db, job_id)
            if job["status"] != "needs_input":
                raise HopperError(f"{job_id} is {job['status']}; nothing is waiting for an answer")
            thread = job["thread"] + [{"at": now(), "kind": "answer", "by": actor, "text": text}]
            self._set(db, job_id, status="queued", thread=thread)
            self._event(db, job_id, "answered", actor)
            return self._get(db, job_id)

    def retry(self, job_id: str, actor: str | None = None) -> dict:
        """Give a failed or cancelled job a fresh set of attempts."""
        with self._tx() as db:
            job = self._get(db, job_id)
            if job["status"] not in ("failed", "cancelled"):
                raise HopperError(f"{job_id} is {job['status']}; only failed or cancelled jobs can be retried")
            self._set(db, job_id, status="queued", attempts=0, finished_at=None,
                      not_before=None, result=None)
            self._event(db, job_id, "retried", actor)
            return self._get(db, job_id)

    # ── repeating jobs ─────────────────────────────────────────────────────────

    @staticmethod
    def _sched(r) -> dict | None:
        d = _row(r)
        if d is not None:
            d["enabled"] = bool(d["enabled"])
            d["allow_overlap"] = bool(d["allow_overlap"])
        return d

    def _get_sched(self, db, schedule_id: str) -> dict:
        s = self._sched(db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone())
        if s is None:
            raise HopperError(f"no repeating job {schedule_id}")
        return s

    def _job_from_schedule(self, db, s: dict, slot_ts: float, manual: bool = False) -> dict:
        """Insert one ordinary job for a schedule. The key names the slot, so the same slot
        can never queue twice while its job is open."""
        slot = sched.slot_key(slot_ts, s["tz"])
        who = f"schedule:{s['id']}"
        job = self._insert(db, s["title"], s["body"], queue=s["queue"], priority=s["priority"],
                           requires=s["requires"], tags=s["tags"], source=s["source"] or who,
                           reply_to=s["reply_to"], key=f"{who}:{slot}", max_attempts=s["max_attempts"],
                           timeout=s["timeout"], done_when=s["done_when"],
                           meta={**s["meta"], "schedule": s["id"], "slot": slot},
                           actor=who, project=s["project"])
        if not job.get("deduplicated"):
            self._event(db, job["id"], "from_schedule", who, schedule=s["id"], spec=s["spec"],
                        slot=slot, **({"manual": True} if manual else {}))
        return job

    def _materialize(self, db, t: float | None = None) -> int:
        """Queue a job for every repeating job that has come due. Returns how many were queued.

        At most one job per schedule per call, however many slots were missed (no backlog after
        downtime). The next run always moves to the first slot after now, and it moves in the same
        transaction that queues the job, so a repeated tick cannot queue the slot twice."""
        t = now() if t is None else t
        made = 0
        due = db.execute("SELECT * FROM schedules WHERE enabled = 1 AND next_run_at IS NOT NULL "
                         "AND next_run_at <= ? ORDER BY next_run_at", (t,)).fetchall()
        for r in due:
            s = self._sched(r)
            slot = s["next_run_at"]
            try:
                upcoming = sched.next_after(s["spec"], s["tz"], slot, t)
            except HopperError as exc:   # can't tell when it is next due: stop it rather than loop
                db.execute("UPDATE schedules SET enabled = 0 WHERE id = ?", (s["id"],))
                alert(f"hopper:schedule:{s['id']}", f"repeating job {s['id']} ({s['title']}) was paused: {exc}")
                continue
            ran = False
            open_job = None if s["allow_overlap"] else db.execute(
                f"SELECT id FROM jobs WHERE status IN ({','.join('?' * len(OPEN_STATES))}) "
                "AND json_extract(meta, '$.schedule') = ? LIMIT 1", (*OPEN_STATES, s["id"])).fetchone()
            if open_job:
                self._event(db, open_job[0], "repeat_skipped", "hopper", schedule=s["id"],
                            slot=sched.slot_key(slot, s["tz"]), reason="the previous run is still open")
            else:
                try:
                    job = self._job_from_schedule(db, s, slot)
                except HopperError as exc:   # e.g. its reply_to is no longer allowed; the rest still run
                    alert(f"hopper:schedule:{s['id']}", f"repeating job {s['id']} ({s['title']}) "
                                                        f"could not queue a job: {exc}")
                else:
                    ran = not job.get("deduplicated")
            made += ran
            db.execute("UPDATE schedules SET next_run_at = ?, last_run_at = CASE WHEN ? THEN ? "
                       "ELSE last_run_at END WHERE id = ?", (upcoming, ran, t, s["id"]))
        return made

    def repeat_add(self, title: str, body: str = "", *, every: str, queue: str = "default",
                   priority=None, requires=None, tags=None, source: str | None = None,
                   reply_to: str | None = None, max_attempts: int = 3, timeout="15m",
                   done_when: str | None = None, project: str | None = None, tz: str | None = None,
                   allow_overlap: bool = False, run_now: bool = False, actor: str | None = None,
                   type: str | None = None, input: dict | None = None) -> dict:
        """Create a repeating job: a job template that is queued again on every slot of `every`
        (see hopper/schedule.py for the forms). Nothing is queued now unless `run_now` is set.
        `tz` names the zone clock times are read in (default: config timezone, else this machine's)."""
        title = (title or "").strip()
        if not title:
            raise HopperError("a repeating job needs a title")
        spec = sched.parse_spec(every)["spec"]
        tz = tz or self.cfg.timezone or sched.local_zone_name()
        sched.zone(tz)
        if int(max_attempts) < 1:
            raise HopperError("max_attempts must be at least 1")
        timeout_s = parse_duration(timeout)
        if timeout_s < 5:
            raise HopperError("timeout must be at least 5 seconds")
        reply_to = sinks.validate(reply_to, self.cfg)
        prio = parse_priority(priority)
        meta: dict = {}
        if type:
            from .media import TYPES
            if type not in TYPES:
                raise HopperError(f"unknown job type {type!r}; known: {', '.join(TYPES)}")
            meta = {"type": type, "input": input or {}}
            requires = sorted(set(_list(requires)) | {f"media.{type}"})
        t = now()
        sid = new_id("s")
        with self._tx() as db:
            db.execute(
                "INSERT INTO schedules(id, spec, title, body, done_when, queue, priority, requires, tags,"
                " project, source, reply_to, timeout, max_attempts, tz, enabled, allow_overlap, meta,"
                " next_run_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
                (sid, spec, title, body or "", done_when, queue, prio, json.dumps(_list(requires)),
                 json.dumps(_list(tags)), (project or "").strip() or None, source or actor, reply_to,
                 timeout_s, int(max_attempts), tz, 1 if allow_overlap else 0, json.dumps(meta),
                 sched.next_run(spec, tz, t), t))
            s = self._get_sched(db, sid)
            job = None
            if run_now:
                job = self._job_from_schedule(db, s, t, manual=True)
                db.execute("UPDATE schedules SET last_run_at = ? WHERE id = ?", (t, sid))
                s = self._get_sched(db, sid)
        if job:
            s["job"] = job
        why = self.unserved(s["queue"], s["requires"])
        if why:
            s["warnings"] = [why]
        return s

    def repeat_list(self) -> list[dict]:
        return [self._sched(r) for r in self._db.execute(
            "SELECT * FROM schedules ORDER BY enabled DESC, next_run_at, created_at").fetchall()]

    def repeat_show(self, schedule_id: str) -> dict:
        s = self._get_sched(self._db, schedule_id)
        s["recent_jobs"] = [dict(r) for r in self._db.execute(
            "SELECT id, status, created_at FROM jobs WHERE json_extract(meta, '$.schedule') = ? "
            "ORDER BY created_at DESC LIMIT 5", (schedule_id,))]
        return s

    def repeat_pause(self, schedule_id: str) -> dict:
        with self._tx() as db:
            self._get_sched(db, schedule_id)
            db.execute("UPDATE schedules SET enabled = 0 WHERE id = ?", (schedule_id,))
            return self._get_sched(db, schedule_id)

    def repeat_resume(self, schedule_id: str) -> dict:
        """Start it again from the next slot; slots missed while paused are not made up."""
        with self._tx() as db:
            s = self._get_sched(db, schedule_id)
            db.execute("UPDATE schedules SET enabled = 1, next_run_at = ? WHERE id = ?",
                       (sched.next_run(s["spec"], s["tz"], now()), schedule_id))
            return self._get_sched(db, schedule_id)

    def repeat_remove(self, schedule_id: str) -> dict:
        """Stop and delete a repeating job. Jobs it already queued are left alone."""
        with self._tx() as db:
            self._get_sched(db, schedule_id)
            db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        return {"removed": schedule_id}

    def repeat_run(self, schedule_id: str) -> dict:
        """Queue one job from this schedule now. The schedule's own timing doesn't move."""
        t = now()
        with self._tx() as db:
            s = self._get_sched(db, schedule_id)
            job = self._job_from_schedule(db, s, t, manual=True)
            if not job.get("deduplicated"):
                db.execute("UPDATE schedules SET last_run_at = ? WHERE id = ?", (t, schedule_id))
        return job

    # ── working ────────────────────────────────────────────────────────────────

    def claim(self, worker: str, caps=None, queues=None, min_priority=0,
              tags=None) -> dict | None:
        """Atomically take the best job this worker can do, or None."""
        if not worker:
            raise HopperError("claim needs a worker name")
        caps = _list(caps)
        queues = _list(queues) or ["default"]
        min_p = parse_priority(min_priority) if min_priority else 0
        t = now()
        with self._tx() as db:
            self._reap(db)
            self._materialize(db)
            self._seen(db, worker, caps=caps, queues=queues)
            q_marks = ",".join("?" * len(queues))
            sql = f"""
              SELECT j.* FROM jobs j
              WHERE j.status = 'queued'
                AND j.queue IN ({q_marks})
                AND (j.not_before IS NULL OR j.not_before <= ?)
                AND j.priority >= ?
                AND NOT EXISTS (SELECT 1 FROM json_each(j.requires) r
                                WHERE r.value NOT IN (SELECT value FROM json_each(?)))
                AND NOT EXISTS (SELECT 1 FROM deps d JOIN jobs p ON p.id = d.depends_on
                                WHERE d.job_id = j.id AND p.status != 'done')
            """
            params: list = [*queues, t, min_p, json.dumps(caps)]
            if tags:
                sql += (" AND EXISTS (SELECT 1 FROM json_each(j.tags) g "
                        "WHERE g.value IN (SELECT value FROM json_each(?)))")
                params.append(json.dumps(_list(tags)))
            candidates = [_row(r) for r in db.execute(sql, params).fetchall()]
            if not candidates:
                return None

            def effective(job):
                pol = self.cfg.policy(job["queue"])
                waited_min = (t - job["created_at"]) / 60
                bonus = min(pol.aging_cap, waited_min / pol.aging_minutes) if pol.aging_minutes > 0 else 0
                return (-(job["priority"] + bonus), job["created_at"])

            job = min(candidates, key=effective)
            self._set(db, job["id"], status="running", lease_owner=worker,
                      lease_expires=t + job["timeout"], attempts=job["attempts"] + 1,
                      started_at=job["started_at"] or t)
            self._event(db, job["id"], "claimed", worker, attempt=job["attempts"] + 1)
            self._seen(db, worker, claimed=job["id"])
            return self.show(job["id"], _db=db)

    def heartbeat(self, job_id: str, worker: str, extend=None, progress: str | None = None) -> dict:
        with self._tx() as db:
            job = self._owned(db, job_id, worker)
            self._seen(db, worker)
            span = parse_duration(extend) if extend else job["timeout"]
            self._set(db, job_id, lease_expires=now() + span)
            if progress:
                self._event(db, job_id, "progress", worker, text=progress)
            return self._get(db, job_id)

    def complete(self, job_id: str, worker: str, summary: str, evidence: str | None = None,
                 artifacts=None, usage: dict | None = None) -> dict:
        summary = (summary or "").strip()
        if not summary:
            raise HopperError("completing a job needs a summary of what was done")
        with self._tx() as db:
            job = self._owned(db, job_id, worker)
            if self.cfg.policy(job["queue"]).require_evidence and not (evidence or "").strip():
                raise HopperError(f"queue {job['queue']!r} requires evidence: what you ran or "
                                  "checked, and what you saw")
            result = {"summary": summary, "evidence": evidence, "artifacts": _list(artifacts),
                      "by": worker, "at": now()}
            if usage:
                self._usage(db, job, worker, usage)
            self._finish(db, job, "done", worker, result=result)
            self._seen(db, worker, done=1)
            return self._get(db, job_id)

    def fail(self, job_id: str, worker: str, reason: str, retry: bool = True) -> dict:
        with self._tx() as db:
            job = self._owned(db, job_id, worker)
            self._seen(db, worker, failed=1)
            if retry and job["attempts"] < job["max_attempts"]:
                backoff = min(3600, 30 * 2 ** (job["attempts"] - 1))
                self._set(db, job_id, status="queued", lease_owner=None, lease_expires=None,
                          not_before=now() + backoff)
                self._event(db, job_id, "retry_scheduled", worker, reason=reason, backoff_s=backoff)
            else:
                self._finish(db, job, "failed", worker, reason=reason,
                             result={"summary": reason, "by": worker, "at": now()})
            return self._get(db, job_id)

    def release(self, job_id: str, worker: str, reason: str | None = None) -> dict:
        """Give a job back untouched; the attempt is not counted."""
        with self._tx() as db:
            job = self._owned(db, job_id, worker)
            self._set(db, job_id, status="queued", lease_owner=None, lease_expires=None,
                      attempts=max(0, job["attempts"] - 1))
            self._event(db, job_id, "released", worker, reason=reason)
            return self._get(db, job_id)

    def ask(self, job_id: str, worker: str, question: str) -> dict:
        """Park the job until the requester answers; the worker is free meanwhile."""
        question = (question or "").strip()
        if not question:
            raise HopperError("ask needs a question")
        with self._tx() as db:
            job = self._owned(db, job_id, worker)
            thread = job["thread"] + [{"at": now(), "kind": "question", "by": worker, "text": question}]
            self._set(db, job_id, status="needs_input", thread=thread, lease_owner=None,
                      lease_expires=None, attempts=max(0, job["attempts"] - 1))
            self._event(db, job_id, "asked", worker)
            job = self._get(db, job_id)
            self._notify(db, job, "needs_input", question)
            return job

    def split(self, job_id: str, worker: str, children: list[dict]) -> dict:
        """Create child jobs and park the parent until they all finish.

        Each child is a dict of add() fields. A child's depends_on may name earlier
        children by position, as '#0', '#1', ... to order them.
        """
        if not children:
            raise HopperError("split needs at least one child")
        allowed = {"title", "body", "queue", "priority", "requires", "tags", "source", "key",
                   "depends_on", "not_before", "max_attempts", "timeout", "done_when", "meta",
                   "project"}
        with self._tx() as db:  # all children or none
            job = self._owned(db, job_id, worker)
            created: list[str] = []
            for i, spec in enumerate(children):
                spec = dict(spec)
                unknown = set(spec) - allowed
                if unknown:
                    raise HopperError(f"child {i}: unknown field(s) {', '.join(sorted(unknown))}")
                if not spec.get("title"):
                    raise HopperError(f"child {i} needs a title")
                deps = []
                for d in _list(spec.pop("depends_on", None)):
                    if d.startswith("#"):
                        idx = int(d[1:]) if d[1:].isdigit() else -1
                        if not 0 <= idx < i:
                            raise HopperError(f"child {i} can only depend on earlier children (got {d})")
                        deps.append(created[idx])
                    else:
                        deps.append(d)
                spec.setdefault("source", f"split:{job_id}")
                child = self._insert(db, spec.pop("title"), spec.pop("body", ""),
                                     parent_id=job_id, depends_on=deps, actor=worker, **spec)
                created.append(child["id"])
            self._set(db, job_id, status="waiting", lease_owner=None, lease_expires=None,
                      attempts=max(0, job["attempts"] - 1))
            self._event(db, job_id, "split", worker, children=created)
            return self.show(job_id, _db=db)

    def wait(self, job_id: str, worker: str) -> dict:
        """Park a job whose children were added separately until they finish."""
        with self._tx() as db:
            self._owned(db, job_id, worker)
            (open_children,) = db.execute(
                "SELECT COUNT(*) FROM jobs WHERE parent_id = ? AND status IN "
                "('queued','running','needs_input','waiting')", (job_id,)).fetchone()
            if not open_children:
                raise HopperError(f"{job_id} has no open children to wait for")
            job = self._get(db, job_id)
            self._set(db, job_id, status="waiting", lease_owner=None, lease_expires=None,
                      attempts=max(0, job["attempts"] - 1))
            self._event(db, job_id, "waiting", worker, children=open_children)
            return self._get(db, job_id)

    # ── reading ────────────────────────────────────────────────────────────────

    def show(self, job_id: str, _db=None) -> dict:
        db = _db or self._db
        job = self._get(db, job_id)
        job["depends_on"] = [r[0] for r in db.execute(
            "SELECT depends_on FROM deps WHERE job_id = ?", (job_id,))]
        job["children"] = [
            {"id": c["id"], "title": c["title"], "status": c["status"],
             "result": json.loads(c["result"]) if c["result"] else None}
            for c in db.execute("SELECT id, title, status, result FROM jobs WHERE parent_id = ? "
                                "ORDER BY created_at", (job_id,))]
        return job

    def list(self, status="open", queue=None, tags=None, source=None, limit: int = 50,
             project: str | None = None) -> list[dict]:
        where, params = [], []
        if status in (None, "", "all"):
            pass
        elif status == "open":
            where.append(f"status IN ({','.join('?' * len(OPEN_STATES))})")
            params += OPEN_STATES
        else:
            states = _list(status)
            bad = [s for s in states if s not in ALL_STATES]
            if bad:
                raise HopperError(f"unknown status {bad[0]!r}; use open, all, or one of {', '.join(ALL_STATES)}")
            where.append(f"status IN ({','.join('?' * len(states))})")
            params += states
        if queue:
            where.append("queue = ?")
            params.append(queue)
        if source:
            where.append("source = ?")
            params.append(source)
        if project:
            where.append("project = ?")
            params.append(project)
        for tag in _list(tags):
            where.append("EXISTS (SELECT 1 FROM json_each(tags) g WHERE g.value = ?)")
            params.append(tag)
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # Running first, then what would be claimed next.
        sql += (" ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'needs_input' THEN 1"
                " WHEN 'queued' THEN 2 WHEN 'waiting' THEN 3 ELSE 4 END,"
                " priority DESC, created_at LIMIT ?")
        params.append(int(limit))
        return [_row(r) for r in self._db.execute(sql, params).fetchall()]

    def events(self, job_id: str) -> list[dict]:
        rows = self._db.execute("SELECT at, kind, actor, data FROM events WHERE job_id = ? "
                                "ORDER BY id", (job_id,)).fetchall()
        return [{"at": r["at"], "kind": r["kind"], "actor": r["actor"],
                 **(json.loads(r["data"]) if r["data"] else {})} for r in rows]

    def stats(self) -> dict:
        with self._tx() as db:
            reaped = self._reap(db)
            self._materialize(db)
        out = {"queues": {}, "reaped": reaped}
        for r in self._db.execute("SELECT queue, status, COUNT(*) n FROM jobs GROUP BY queue, status"):
            out["queues"].setdefault(r["queue"], {})[r["status"]] = r["n"]
        oldest = self._db.execute(
            "SELECT MIN(created_at) FROM jobs WHERE status = 'queued' AND "
            "(not_before IS NULL OR not_before <= ?)", (now(),)).fetchone()[0]
        out["oldest_queued_s"] = round(now() - oldest) if oldest else None
        out["outbox_pending"] = self._db.execute(
            "SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL AND attempts < ?",
            (_OUTBOX_GIVE_UP,)).fetchone()[0]
        out["outbox_stuck"] = self._db.execute(
            "SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL AND attempts >= ?",
            (_OUTBOX_GIVE_UP,)).fetchone()[0]
        return out

    # ── routing: who could take a job ─────────────────────────────────────────

    def serving(self, queue: str, requires=None, *, _workers=None) -> list[str]:
        """Names of queue workers that are alive and could claim a job on `queue` needing `requires`."""
        need = set(_list(requires))
        return [w["name"] for w in (_workers if _workers is not None else self.workers())
                if w.get("kind") != "session" and w["status"] != "offline"
                and queue in w["queues"] and need <= set(w["caps"])]

    def unserved(self, queue: str, requires=None, *, _workers=None) -> str | None:
        """Why no live worker can take this job, or None when one can."""
        ws = _workers if _workers is not None else self.workers()
        if self.serving(queue, requires, _workers=ws):
            return None
        live = [w for w in ws if w.get("kind") != "session" and w["status"] != "offline"]
        need = _list(requires)
        on_queue = [w for w in live if queue in w["queues"]]
        if on_queue:
            return (f"no live worker on queue {queue!r} has {', '.join(need)}; "
                    f"its workers offer: {', '.join(sorted({c for w in on_queue for c in w['caps']})) or 'nothing'}")
        hint = ""
        if need:
            able = sorted({q for w in live if set(need) <= set(w["caps"]) for q in w["queues"]})
            if able:
                hint = f"; workers with {', '.join(need)} serve: {', '.join(able)}"
        return (f"no live worker serves queue {queue!r}{hint}. "
                f"Use queue 'auto' with requires to let Hopper pick the worker")

    # ── live view (the web UI and `hop serve` read these) ──────────────────────

    SESSION_BUSY_S, SESSION_AWAY_S, SESSION_OFF_S = 120, 1800, 2 * 3600   # past OFF a session is forgotten
    ONLINE_S, AWAY_S = 60, 900   # seen within a minute = online; within 15 min = away

    def workers(self) -> list[dict]:
        """Everything that has claimed work, with a live status and what it is doing now."""
        t = now()
        busy: dict[str, list[dict]] = {}
        for r in self._db.execute("SELECT id, title, queue, lease_owner, started_at, lease_expires "
                                  "FROM jobs WHERE status = 'running' AND lease_owner IS NOT NULL"):
            busy.setdefault(r["lease_owner"], []).append(
                {"id": r["id"], "title": r["title"], "queue": r["queue"], "started_at": r["started_at"]})
        out = []
        for r in self._db.execute("SELECT * FROM workers ORDER BY last_seen DESC"):
            w = dict(r)
            w["caps"], w["queues"] = json.loads(w["caps"]), json.loads(w["queues"])
            age = t - w["last_seen"]
            # remote callers are named "<token>/<name>", and the token is the machine; local ones are this host
            w["machine"] = w["name"].split("/")[0] if w["addr"] else socket.gethostname().split(".")[0].lower()
            jobs = busy.get(w["name"], [])
            w["running"] = jobs
            if w.get("kind") == "session":   # pinged on activity, so it stays "online" while idle in a terminal
                working = bool(w.get("doing")) and w["doing"] != "idle" and age < self.SESSION_BUSY_S
                w["status"] = ("busy" if working else "online" if age < self.SESSION_AWAY_S
                               else "away" if age < self.SESSION_OFF_S else "offline")
            else:
                w["status"] = ("busy" if jobs and age < self.AWAY_S else
                               "online" if age < self.ONLINE_S else "away" if age < self.AWAY_S else "offline")
            w["seen_ago_s"] = round(age, 1)
            out.append(w)
        # A worker or session that is no longer live (offline, holding no running job) is
        # forgotten, not listed forever; it reappears the moment it claims or pings again.
        dead = [w["name"] for w in out if w["status"] == "offline" and not w["running"]]
        if dead:
            with self._tx() as db:
                db.executemany("DELETE FROM workers WHERE name = ?", [(n,) for n in dead])
            out = [w for w in out if w["name"] not in dead]
        return out

    def activity(self, limit: int = 40, since_id: int = 0) -> list[dict]:
        """The newest events across all jobs, plus session pulses, newest first."""
        rows = self._db.execute(
            "SELECT e.id, e.at, e.kind, e.actor, e.data, e.job_id, j.title, j.queue FROM events e "
            "LEFT JOIN jobs j ON j.id = e.job_id WHERE e.id > ? ORDER BY e.id DESC LIMIT ?",
            (int(since_id), int(limit))).fetchall()
        out = []
        for r in rows:
            d = json.loads(r["data"]) if r["data"] else {}
            out.append({"id": r["id"], "at": r["at"], "kind": r["kind"], "actor": r["actor"],
                        "job_id": r["job_id"], "title": r["title"], "queue": r["queue"],
                        "text": d.get("text") or d.get("reason")})
        if not since_id:
            out += [{"id": f"p{r['id']}", "at": r["at"], "kind": "pulse", "actor": r["worker"], "job_id": None,
                     "title": r["text"], "queue": None, "text": None}
                    for r in self._db.execute("SELECT * FROM pulses ORDER BY id DESC LIMIT ?", (int(limit),))]
            out = sorted(out, key=lambda e: e["at"], reverse=True)[:int(limit)]
        return out

    def overview(self, finished: int = 100, open_limit: int = 300) -> dict:
        """One snapshot of everything a dashboard shows. Read-only and cheap."""
        t = now()
        db = self._db
        counts = {s: 0 for s in ALL_STATES}
        queues: dict[str, dict] = {}
        for r in db.execute("SELECT queue, status, COUNT(*) n FROM jobs GROUP BY queue, status"):
            counts[r["status"]] = counts.get(r["status"], 0) + r["n"]
            queues.setdefault(r["queue"], {})[r["status"]] = r["n"]
        oldest = db.execute("SELECT MIN(created_at) FROM jobs WHERE status = 'queued' AND "
                            "(not_before IS NULL OR not_before <= ?)", (t,)).fetchone()[0]

        def slim(r):
            j = _row(r)
            res = j.get("result") or {}
            last = db.execute("SELECT data FROM events WHERE job_id = ? AND kind = 'progress' "
                              "ORDER BY id DESC LIMIT 1", (j["id"],)).fetchone() if j["status"] == "running" else None
            return {k: j.get(k) for k in ("id", "queue", "title", "status", "priority", "project", "source",
                                          "tags", "lease_owner", "attempts", "max_attempts", "created_at",
                                          "started_at", "finished_at", "updated_at", "not_before", "parent_id")} | {
                "summary": (res.get("summary") or "")[:200] if isinstance(res, dict) else "",
                "progress": (json.loads(last["data"]).get("text") if last and last["data"] else None)}

        marks = ",".join("?" * len(OPEN_STATES))
        jobs = [slim(r) for r in db.execute(
            f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY CASE status WHEN 'running' THEN 0 "
            "WHEN 'needs_input' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END, priority DESC, created_at LIMIT ?",
            (*OPEN_STATES, int(open_limit)))]
        jobs += [slim(r) for r in db.execute(
            "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled') "
            "ORDER BY finished_at DESC LIMIT ?", (int(finished),))]
        hour = 3600
        base = int(t // hour) * hour - 23 * hour
        per_hour = {"done": [0] * 24, "failed": [0] * 24}
        for r in db.execute("SELECT status, finished_at FROM jobs WHERE status IN ('done','failed') "
                            "AND finished_at >= ?", (base,)):
            per_hour[r["status"]][min(23, int((r["finished_at"] - base) // hour))] += 1
        cost_days = [dict(r) for r in db.execute(
            "SELECT date(at, 'unixepoch', 'localtime') AS day, COALESCE(SUM(cost_usd), 0) AS cost, COUNT(*) AS runs, "
            "COALESCE(SUM(duration_s), 0) AS run_s FROM usage WHERE at >= ? GROUP BY day ORDER BY day", (t - 7 * 86400,))]
        sources = [dict(r) for r in db.execute(
            "SELECT COALESCE(source, '(none)') AS source, COUNT(*) AS n, MAX(created_at) AS last_at FROM jobs "
            "WHERE created_at >= ? GROUP BY source ORDER BY n DESC", (t - 86400,))]
        ws = self.workers()
        unserved = {}
        for r in db.execute("SELECT id, queue, requires FROM jobs WHERE status = 'queued'"):
            why = self.unserved(r["queue"], json.loads(r["requires"]), _workers=ws)
            if why:
                unserved[r["id"]] = why
        return {"now": t, "counts": counts, "queues": queues,
                "oldest_queued_s": round(t - oldest) if oldest else None,
                "workers": ws, "unserved": unserved, "jobs": jobs, "activity": self.activity(40),
                "per_hour": {"start": base, **per_hour}, "cost_days": cost_days, "sources": sources,
                "outbox_pending": db.execute("SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL "
                                             "AND attempts < ?", (_OUTBOX_GIVE_UP,)).fetchone()[0],
                "outbox_stuck": db.execute("SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL "
                                           "AND attempts >= ?", (_OUTBOX_GIVE_UP,)).fetchone()[0]}

    # ── usage and reports ──────────────────────────────────────────────────────

    def _usage(self, db, job: dict, worker: str | None, usage: dict) -> None:
        unknown = set(usage) - set(USAGE_NUMBERS) - {"model", "attempt"}
        if unknown:
            raise HopperError(f"unknown usage field(s) {', '.join(sorted(unknown))}; "
                              f"use {', '.join(USAGE_NUMBERS)}, model")
        nums = {}
        for k in USAGE_NUMBERS:
            v = usage.get(k)
            if v in (None, ""):
                continue
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise HopperError(f"usage {k} must be a number, got {v!r}") from None
            if v < 0:
                raise HopperError(f"usage {k} can't be negative")
            nums[k] = v if k in ("duration_s", "cost_usd") else int(v)
        if not nums:
            raise HopperError("usage needs at least one of " + ", ".join(USAGE_NUMBERS))
        attempt = usage.get("attempt") or job["attempts"] or None
        db.execute(
            "INSERT INTO usage(job_id, at, worker, project, queue, attempt, duration_s, cost_usd,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, model)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job["id"], now(), worker, job.get("project"), job["queue"], attempt,
             *(nums.get(k) for k in USAGE_NUMBERS), usage.get("model") or None))
        self._event(db, job["id"], "usage", worker, **nums)

    def record_usage(self, job_id: str, worker: str | None = None, **usage) -> dict:
        """Record what one run of a job cost: duration_s, cost_usd, input/output/cache
        token counts and model. Call once per attempt; failed attempts count too."""
        with self._tx() as db:
            self._usage(db, self._get(db, job_id), worker, usage)
            return self._get(db, job_id)

    def usage(self, job_id: str) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM usage WHERE job_id = ? ORDER BY id", (job_id,)).fetchall()]

    def report(self, since=None, until=None, by: str = "project", project: str | None = None,
               queue: str | None = None) -> dict:
        """Time and money by project (or queue, worker, day, week) over a window.

        Job figures cover jobs that finished in the window; cost covers runs recorded in
        it. since/until take ISO times, epochs, or an age like '7d' (meaning 7 days ago)."""
        if by not in REPORT_BY:
            raise HopperError(f"can't report by {by!r}; use one of {', '.join(REPORT_BY)}")
        start = parse_since(since) if since not in (None, "") else 0.0
        end = parse_since(until) if until not in (None, "") else now()
        if start >= end:
            raise HopperError("the report window is empty: since must be before until")

        def key_sql(ts_col: str, kind: str) -> str:
            if by == "day":
                return f"date({ts_col}, 'unixepoch', 'localtime')"
            if by == "week":
                return f"strftime('%Y-W%W', {ts_col}, 'unixepoch', 'localtime')"
            if by == "worker":
                return "json_extract(j.result, '$.by')" if kind == "jobs" else "u.worker"
            return f"{'j' if kind == 'jobs' else 'u'}.{by}"

        def filters(alias: str) -> tuple[str, list]:
            sql, params = "", []
            if project:
                sql += f" AND {alias}.project = ?"
                params.append(project)
            if queue:
                sql += f" AND {alias}.queue = ?"
                params.append(queue)
            return sql, params

        rows: dict = {}

        def row(key):
            k = key if key not in (None, "") else "(none)"
            return rows.setdefault(k, {
                "key": k, "jobs": 0, "done": 0, "failed": 0, "cancelled": 0, "started": 0, "retries": 0,
                "wait_s": 0.0, "run_s": 0.0, "runs": 0, "priced_runs": 0, "cost_usd": 0.0,
                "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                "cache_write_tokens": 0})

        f_sql, f_params = filters("j")
        for r in self._db.execute(f"""
            SELECT {key_sql('j.finished_at', 'jobs')} AS k, j.status,
                   COUNT(*) AS n, COUNT(j.started_at) AS started,
                   SUM(MAX(j.attempts - 1, 0)) AS retries,
                   SUM(CASE WHEN j.started_at IS NOT NULL THEN j.started_at - j.created_at ELSE 0 END) AS wait_s,
                   SUM(COALESCE((SELECT SUM(u.duration_s) FROM usage u WHERE u.job_id = j.id),
                                CASE WHEN j.started_at IS NOT NULL THEN j.finished_at - j.started_at END, 0)) AS run_s
            FROM jobs j
            WHERE j.status IN ('done','failed','cancelled')
              AND j.finished_at >= ? AND j.finished_at < ? {f_sql}
            GROUP BY k, j.status""", (start, end, *f_params)):
            g = row(r["k"])
            g["jobs"] += r["n"]
            g[r["status"]] += r["n"]
            g["started"] += r["started"]
            g["retries"] += r["retries"] or 0
            g["wait_s"] += r["wait_s"] or 0
            g["run_s"] += r["run_s"] or 0

        f_sql, f_params = filters("u")
        for r in self._db.execute(f"""
            SELECT {key_sql('u.at', 'usage')} AS k, COUNT(*) AS runs,
                   COUNT(u.cost_usd) AS priced_runs, COALESCE(SUM(u.cost_usd), 0) AS cost_usd,
                   COALESCE(SUM(u.input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(u.output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(u.cache_read_tokens), 0) AS cache_read_tokens,
                   COALESCE(SUM(u.cache_write_tokens), 0) AS cache_write_tokens
            FROM usage u WHERE u.at >= ? AND u.at < ? {f_sql}
            GROUP BY k""", (start, end, *f_params)):
            g = row(r["k"])
            for k in ("runs", "priced_runs", "cost_usd", "input_tokens", "output_tokens",
                      "cache_read_tokens", "cache_write_tokens"):
                g[k] += r[k]

        out = sorted(rows.values(), key=lambda g: (g["key"] if by in ("day", "week") else
                                                    (-g["cost_usd"], -g["run_s"], g["key"])))
        total = {k: sum(g[k] for g in out) for k in out[0] if k != "key"} if out else {}
        for g in out + ([total] if total else []):
            g["cost_usd"] = round(g["cost_usd"], 6)
            g["wait_s"] = round(g["wait_s"], 1)
            g["run_s"] = round(g["run_s"], 1)
        return {"since": start or None, "until": end, "by": by, "rows": out, "total": total}

    # ── housekeeping ───────────────────────────────────────────────────────────

    def flush(self, limit: int = 50) -> dict:
        """Deliver due notices. Failures back off and retry; nothing is lost."""
        due = self._db.execute(
            "SELECT * FROM outbox WHERE delivered_at IS NULL AND next_at <= ? AND attempts < ? "
            "ORDER BY id LIMIT ?", (now(), _OUTBOX_GIVE_UP, limit)).fetchall()
        sent = failed = 0
        gave_up: dict[str, list] = {}
        for r in due:
            try:
                sinks.deliver(r["target"], json.loads(r["payload"]), self.cfg)
            except Exception as exc:  # any sink failure is recorded and retried
                failed += 1
                backoff = min(3600, 15 * 2 ** r["attempts"])
                self._db.execute("UPDATE outbox SET attempts = attempts + 1, next_at = ?, "
                                 "last_error = ? WHERE id = ?",
                                 (now() + backoff, str(exc)[:500], r["id"]))
                if r["attempts"] + 1 >= _OUTBOX_GIVE_UP:
                    gave_up.setdefault(r["target"].partition(":")[0], []).append((r["job_id"], str(exc)))
            else:
                sent += 1
                self._db.execute("UPDATE outbox SET delivered_at = ?, attempts = attempts + 1 "
                                 "WHERE id = ?", (now(), r["id"]))
        # Only the scheme: a webhook target can carry a secret in its URL. Said once per notice,
        # on the attempt that gives up, so a notice stuck for days doesn't repeat itself.
        for scheme, notices in gave_up.items():
            jobs = ", ".join(job_id for job_id, _ in notices[:5])
            alert(f"hopper:undeliverable:{scheme}",
                  f"{len(notices)} {scheme} notice(s) undeliverable after {_OUTBOX_GIVE_UP} attempts "
                  f"and will not be retried (jobs: {jobs}). Last error: {notices[-1][1][:200]}")
        return {"sent": sent, "failed": failed}

    def gc(self, days: float | None = None) -> dict:
        """Trim finished history older than `days` (default: config history_days)."""
        cutoff = now() - 86400 * (self.cfg.history_days if days is None else float(days))
        with self._tx() as db:
            ids = [r[0] for r in db.execute(
                f"SELECT id FROM jobs WHERE status IN ({','.join('?' * len(TERMINAL_STATES))}) "
                "AND finished_at < ? AND id NOT IN (SELECT parent_id FROM jobs WHERE "
                "parent_id IS NOT NULL AND status IN ('queued','running','needs_input','waiting'))",
                (*TERMINAL_STATES, cutoff))]
            for chunk in (ids[i:i + 500] for i in range(0, len(ids), 500)):
                marks = ",".join("?" * len(chunk))
                db.execute(f"DELETE FROM events WHERE job_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM deps WHERE job_id IN ({marks}) OR depends_on IN ({marks})",
                           chunk + chunk)
                db.execute(f"DELETE FROM outbox WHERE job_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM jobs WHERE id IN ({marks})", chunk)
            db.execute("DELETE FROM outbox WHERE delivered_at IS NOT NULL AND delivered_at < ?",
                       (cutoff,))
        return {"removed": len(ids)}
