import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from hopper import Hopper, HopperError, cli, mcp
from hopper.api import OPS, allowed
from hopper.config import Config
from hopper.schedule import next_after, next_run, parse_spec, slot_key

CHI = ZoneInfo("America/Chicago")


def ts(y, mo, d, h=0, mi=0, zone=CHI) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=zone).timestamp()


def make(tmp) -> Hopper:
    return Hopper(config=Config(db=os.path.join(tmp, "h.db"), file_dir=os.path.join(tmp, "notices")))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.h = make(self.tmp)

    def tearDown(self):
        self.h.close()
        self._tmp.cleanup()

    def tick(self, t):
        with self.h._tx() as db:
            return self.h._materialize(db, t)

    def jobs(self):
        return self.h.list(status="all")


class Specs(unittest.TestCase):
    def test_valid_forms(self):
        self.assertEqual(parse_spec("daily@07:00")["spec"], "daily@07:00")
        self.assertEqual(parse_spec("Daily@7:05")["spec"], "daily@07:05")
        self.assertEqual(parse_spec("weekdays@07:00")["days"], (0, 1, 2, 3, 4))
        self.assertEqual(parse_spec("thu,mon@09:30")["spec"], "mon,thu@09:30")
        self.assertEqual(parse_spec("hourly")["kind"], "hourly")
        self.assertEqual(parse_spec("15m")["seconds"], 900)
        self.assertEqual(parse_spec("2h")["seconds"], 7200)
        self.assertEqual(parse_spec("1d")["seconds"], 86400)

    def test_invalid_forms(self):
        for bad in ("", "daily", "daily@25:00", "daily@07:60", "daily@7", "funday@07:00", "mon,xyz@07:00",
                    "weekly", "0m", "10s", "-5m", "every 2h", "hourly@07:00", "@07:00", None):
            with self.assertRaises(HopperError, msg=repr(bad)) as cm:
                parse_spec(bad)
            self.assertIn("daily@07:00", str(cm.exception))


class NextRun(unittest.TestCase):
    def test_clock_stays_local_across_spring_forward(self):
        # US clocks jump forward on 2026-03-08: the day between is 23 hours long.
        a = ts(2026, 3, 7, 7)
        b = next_run("daily@07:00", "America/Chicago", a)
        self.assertEqual(b, ts(2026, 3, 8, 7))
        self.assertEqual(b - a, 23 * 3600)
        self.assertEqual(datetime.fromtimestamp(b, CHI).hour, 7)

    def test_clock_stays_local_across_fall_back(self):
        a = ts(2026, 10, 31, 7)
        b = next_run("daily@07:00", "America/Chicago", a)
        self.assertEqual(b, ts(2026, 11, 1, 7))
        self.assertEqual(b - a, 25 * 3600)
        self.assertEqual(next_run("daily@07:00", "America/Chicago", b), ts(2026, 11, 2, 7))

    def test_time_inside_the_skipped_hour_runs_once(self):
        a = ts(2026, 3, 7, 12)
        b = next_run("daily@02:30", "America/Chicago", a)   # 02:30 does not exist on 2026-03-08
        self.assertTrue(ts(2026, 3, 8, 1, 59) < b < ts(2026, 3, 8, 4))
        self.assertEqual(next_run("daily@02:30", "America/Chicago", b), ts(2026, 3, 9, 2, 30))

    def test_strictly_after(self):
        at = ts(2026, 11, 23, 7)
        self.assertEqual(next_run("daily@07:00", "America/Chicago", at), ts(2026, 11, 24, 7))
        self.assertEqual(next_run("daily@07:00", "America/Chicago", at - 1), at)

    def test_weekdays_skip_the_weekend(self):
        fri = ts(2026, 11, 20, 8)   # a Friday
        self.assertEqual(next_run("weekdays@07:00", "America/Chicago", fri), ts(2026, 11, 23, 7))

    def test_day_list(self):
        mon = ts(2026, 11, 23, 10)   # a Monday after 09:30
        self.assertEqual(next_run("mon,thu@09:30", "America/Chicago", mon), ts(2026, 11, 26, 9, 30))
        self.assertEqual(next_run("mon,thu@09:30", "America/Chicago", ts(2026, 11, 26, 10)), ts(2026, 11, 30, 9, 30))

    def test_hourly_and_interval(self):
        self.assertEqual(next_run("hourly", "America/Chicago", ts(2026, 11, 23, 7, 20)), ts(2026, 11, 23, 8))
        self.assertEqual(next_run("hourly", "America/Chicago", ts(2026, 11, 23, 8)), ts(2026, 11, 23, 9))
        self.assertEqual(next_run("15m", "UTC", 1000.0), 1900.0)

    def test_interval_stays_on_its_grid(self):
        self.assertEqual(next_after("15m", "UTC", 1000.0, 1010.0), 1900.0)
        self.assertEqual(next_after("15m", "UTC", 1000.0, 5000.0), 1000.0 + 900 * 5)

    def test_other_zone(self):
        tokyo = ZoneInfo("Asia/Tokyo")
        self.assertEqual(next_run("daily@07:00", "Asia/Tokyo", ts(2026, 11, 23, 8, zone=tokyo)),
                         ts(2026, 11, 24, 7, zone=tokyo))

    def test_unknown_zone(self):
        with self.assertRaises(HopperError):
            next_run("daily@07:00", "Mars/Olympus", 0.0)

    def test_slot_key_carries_the_offset(self):
        self.assertEqual(slot_key(ts(2026, 11, 24, 7), "America/Chicago"), "2026-11-24T07:00:00-0600")
        self.assertEqual(slot_key(ts(2026, 7, 4, 7), "America/Chicago"), "2026-07-04T07:00:00-0500")


class Materialize(Base):
    def add(self, **kw):
        kw.setdefault("tz", "America/Chicago")
        kw.setdefault("every", "daily@07:00")
        return self.h.repeat_add("Lights bright green", "set the strip", queue="auto", requires=["leds"],
                                 priority="high", tags=["home"], project="home", reply_to=None, **kw)

    def test_creating_queues_nothing(self):
        s = self.add()
        self.assertEqual(self.jobs(), [])
        self.assertTrue(s["enabled"])
        self.assertGreater(s["next_run_at"], s["created_at"])
        self.assertEqual(s["requires"], ["leds"])

    def test_one_job_then_none(self):
        s = self.add()
        due = s["next_run_at"]
        self.assertEqual(self.tick(due - 1), 0)
        self.assertEqual(self.tick(due + 5), 1)
        (job,) = self.jobs()
        self.assertEqual((job["title"], job["body"], job["queue"], job["priority"], job["requires"],
                          job["tags"], job["project"]),
                         ("Lights bright green", "set the strip", "auto", 70, ["leds"], ["home"], "home"))
        self.assertEqual(job["key"], f"schedule:{s['id']}:{slot_key(due, 'America/Chicago')}")
        self.assertEqual(job["source"], f"schedule:{s['id']}")
        self.assertEqual(job["meta"]["schedule"], s["id"])
        self.assertEqual(self.tick(due + 6), 0)
        self.assertEqual(self.tick(due + 3600), 0)
        self.assertEqual(len(self.jobs()), 1)
        after = self.h.repeat_show(s["id"])
        self.assertEqual(after["next_run_at"], next_run("daily@07:00", "America/Chicago", due))
        self.assertEqual(after["last_run_at"], due + 5)

    def test_history_names_the_schedule(self):
        s = self.add()
        self.tick(s["next_run_at"])
        (job,) = self.jobs()
        ev = [e for e in self.h.events(job["id"]) if e["kind"] == "from_schedule"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["schedule"], s["id"])
        self.assertEqual(ev[0]["actor"], f"schedule:{s['id']}")

    def test_same_slot_never_queues_twice(self):
        s = self.add()
        due = s["next_run_at"]
        self.tick(due)
        # Pretend the schedule row was rewound (a crash replay): the slot key still stops a duplicate.
        self.h._db.execute("UPDATE schedules SET next_run_at = ? WHERE id = ?", (due, s["id"]))
        self.h._db.execute("UPDATE schedules SET allow_overlap = 1 WHERE id = ?", (s["id"],))
        self.assertEqual(self.tick(due + 1), 0)
        self.assertEqual(len(self.jobs()), 1)

    def test_missed_slots_make_one_job(self):
        s = self.add()
        due = s["next_run_at"]
        self.assertEqual(self.tick(due + 5 * 86400 + 60), 1)   # server was down for five days
        self.assertEqual(len(self.jobs()), 1)
        nxt = self.h.repeat_show(s["id"])["next_run_at"]
        self.assertGreater(nxt, due + 5 * 86400 + 60)
        self.assertLessEqual(nxt, due + 6 * 86400 + 60)

    def test_missed_interval_slots_make_one_job(self):
        s = self.add(every="15m")
        due = s["next_run_at"]
        self.assertEqual(self.tick(due + 3 * 3600), 1)
        self.assertEqual(len(self.jobs()), 1)
        nxt = self.h.repeat_show(s["id"])["next_run_at"]
        self.assertEqual((nxt - due) % 900, 0)
        self.assertGreater(nxt, due + 3 * 3600)

    def test_overlap_guard_skips_but_advances(self):
        s = self.add()
        first = s["next_run_at"]
        self.tick(first)
        (job,) = self.jobs()
        second = self.h.repeat_show(s["id"])["next_run_at"]
        self.assertEqual(self.tick(second + 1), 0)            # first job is still queued
        self.assertEqual(len(self.jobs()), 1)
        self.assertGreater(self.h.repeat_show(s["id"])["next_run_at"], second)
        skipped = [e for e in self.h.events(job["id"]) if e["kind"] == "repeat_skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["schedule"], s["id"])
        # once the job is finished the next slot queues again
        self.h.claim("w", caps=["leds"], queues=["auto"])
        self.h.complete(job["id"], "w", "done")
        third = self.h.repeat_show(s["id"])["next_run_at"]
        self.assertEqual(self.tick(third + 1), 1)
        self.assertEqual(len(self.jobs()), 2)

    def test_allow_overlap(self):
        s = self.add(allow_overlap=True)
        self.tick(s["next_run_at"])
        second = self.h.repeat_show(s["id"])["next_run_at"]
        self.assertEqual(self.tick(second + 1), 1)
        self.assertEqual(len(self.jobs()), 2)

    def test_pause_and_resume(self):
        s = self.add()
        self.h._db.execute("UPDATE schedules SET next_run_at = 1000 WHERE id = ?", (s["id"],))   # long overdue
        self.assertFalse(self.h.repeat_pause(s["id"])["enabled"])
        self.assertEqual(self.tick(2000), 0)
        self.assertEqual(self.jobs(), [])
        resumed = self.h.repeat_resume(s["id"])
        self.assertTrue(resumed["enabled"])
        self.assertEqual(resumed["next_run_at"], s["next_run_at"])   # the next real slot, not the overdue one
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.tick(resumed["next_run_at"]), 1)

    def test_remove(self):
        s = self.add()
        self.tick(s["next_run_at"])
        self.assertEqual(self.h.repeat_remove(s["id"]), {"removed": s["id"]})
        self.assertEqual(self.h.repeat_list(), [])
        self.assertEqual(len(self.jobs()), 1)   # the job it already queued stays
        with self.assertRaises(HopperError):
            self.h.repeat_show(s["id"])

    def test_run_now_keeps_the_schedule(self):
        s = self.add()
        job = self.h.repeat_run(s["id"])
        self.assertEqual(job["meta"]["schedule"], s["id"])
        self.assertEqual(self.h.repeat_show(s["id"])["next_run_at"], s["next_run_at"])
        self.assertTrue(self.h.events(job["id"])[-1]["manual"])

    def test_claim_and_stats_queue_due_jobs(self):
        s = self.add()
        self.h._db.execute("UPDATE schedules SET next_run_at = 1 WHERE id = ?", (s["id"],))
        job = self.h.claim("w", caps=["leds"], queues=["auto"])
        self.assertIsNotNone(job)
        self.assertEqual(job["meta"]["schedule"], s["id"])
        self.h.complete(job["id"], "w", "done")
        self.h._db.execute("UPDATE schedules SET next_run_at = 1 WHERE id = ?", (s["id"],))
        self.h.stats()
        self.assertEqual(len(self.jobs()), 2)

    def test_typed_job_template(self):
        s = self.h.repeat_add("a fox at dusk", every="1d", type="image", input={"prompt": "a fox at dusk"},
                              tz="UTC")
        self.assertEqual(s["requires"], ["media.image"])
        self.tick(s["next_run_at"])
        (job,) = self.jobs()
        self.assertEqual(job["meta"]["type"], "image")
        self.assertEqual(job["requires"], ["media.image"])

    def test_bad_input_is_refused(self):
        with self.assertRaises(HopperError):
            self.add(every="whenever")
        with self.assertRaises(HopperError):
            self.add(tz="Nowhere/Land")
        with self.assertRaises(HopperError):
            self.h.repeat_add("", every="1d")
        with self.assertRaises(HopperError):
            self.h.repeat_run("s_nope")

    def test_default_zone_comes_from_config(self):
        self.h.cfg.timezone = "Asia/Tokyo"
        self.assertEqual(self.h.repeat_add("x", every="daily@07:00")["tz"], "Asia/Tokyo")

    def test_old_database_gains_the_table(self):
        path = os.path.join(self.tmp, "old.db")
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE jobs (id TEXT PRIMARY KEY, queue TEXT NOT NULL DEFAULT 'default',"
                         " title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', done_when TEXT,"
                         " priority INTEGER NOT NULL DEFAULT 50, status TEXT NOT NULL DEFAULT 'queued',"
                         " requires TEXT NOT NULL DEFAULT '[]', tags TEXT NOT NULL DEFAULT '[]', source TEXT,"
                         " reply_to TEXT, key TEXT, parent_id TEXT, not_before REAL,"
                         " max_attempts INTEGER NOT NULL DEFAULT 3, attempts INTEGER NOT NULL DEFAULT 0,"
                         " timeout REAL NOT NULL DEFAULT 900, lease_owner TEXT, lease_expires REAL,"
                         " created_at REAL NOT NULL, updated_at REAL NOT NULL, started_at REAL,"
                         " finished_at REAL, result TEXT, thread TEXT NOT NULL DEFAULT '[]',"
                         " meta TEXT NOT NULL DEFAULT '{}');"
                         " CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT); INSERT INTO meta VALUES ('schema','3');"
                         " INSERT INTO jobs(id, title, created_at, updated_at) VALUES ('j_old','old',1,1);")
        db.close()
        old = Hopper(config=Config(db=path, file_dir=os.path.join(self.tmp, "n")))
        try:
            self.assertEqual(old.repeat_list(), [])
            self.assertEqual(old.show("j_old")["title"], "old")
            self.assertEqual(old.repeat_add("x", every="1h", tz="UTC")["spec"], "1h")
        finally:
            old.close()


class Interfaces(Base):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli._run(cli.build_parser().parse_args(["--db", self.h.db_path, *argv]))
        return code, out.getvalue(), err.getvalue()

    def test_add_every_makes_a_schedule_and_no_job(self):
        code, out, _ = self.run_cli("add", "Lights bright green", "-q", "auto", "-r", "leds",
                                    "--every", "daily@07:00", "--tz", "America/Chicago")
        self.assertEqual(code, 0)
        self.assertIn("daily@07:00", out)
        self.assertIn("next run", out)
        self.assertEqual(self.jobs(), [])
        (s,) = self.h.repeat_list()
        self.assertEqual((s["title"], s["queue"], s["requires"], s["tz"]),
                         ("Lights bright green", "auto", ["leds"], "America/Chicago"))
        self.assertTrue(out.startswith(s["id"]))

    def test_add_every_with_now_queues_one(self):
        code, out, _ = self.run_cli("add", "x", "--every", "1h", "--tz", "UTC", "--now")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.jobs()), 1)
        self.assertIn("queued now", out)

    def test_senseless_combinations_are_refused(self):
        for extra in (["--at", "+1h"], ["--after", "j_1"], ["--key", "k"]):
            with self.assertRaises(HopperError) as cm:
                self.run_cli("add", "x", "--every", "1h", *extra)
            self.assertIn(extra[0], str(cm.exception))
        with self.assertRaises(HopperError):
            self.run_cli("add", "x", "--every", "sometimes")
        with self.assertRaises(HopperError):
            self.run_cli("add", "x", "--tz", "UTC")
        self.assertEqual(self.h.repeat_list(), [])

    def test_plain_add_still_queues(self):
        code, out, _ = self.run_cli("add", "plain", "--key", "k1", "--at", "+1h")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.h.repeat_list(), [])

    def test_repeat_commands(self):
        s = self.h.repeat_add("Nightly", every="daily@02:00", tz="UTC")
        sid = s["id"]
        _, out, _ = self.run_cli("repeat", "ls")
        self.assertIn(sid, out)
        self.assertIn("daily@02:00", out)
        _, out, _ = self.run_cli("repeat", "show", sid)
        self.assertIn("Nightly", out)
        _, out, _ = self.run_cli("repeat", "pause", sid)
        self.assertIn("[paused]", out)
        _, out, _ = self.run_cli("repeat", "resume", sid)
        self.assertNotIn("[paused]", out)
        code, out, _ = self.run_cli("repeat", "run", sid)
        self.assertEqual(code, 0)
        (job,) = self.jobs()
        self.assertEqual(out.strip(), job["id"])
        self.assertEqual(self.h.repeat_show(sid)["next_run_at"], s["next_run_at"])
        _, out, _ = self.run_cli("repeat", "rm", sid)
        self.assertIn("removed", out)
        _, out, _ = self.run_cli("repeat", "ls", "--json")
        self.assertEqual(json.loads(out), [])

    def test_operations_are_in_the_shared_table(self):
        for op in ("repeat_add", "repeat_pause", "repeat_resume", "repeat_remove", "repeat_run"):
            self.assertEqual(OPS[op], "produce")
        self.assertEqual(OPS["repeat_list"], "read")
        self.assertEqual(OPS["repeat_show"], "read")
        self.assertTrue(allowed(("produce",), "repeat_add"))
        self.assertFalse(allowed(("read",), "repeat_add"))
        self.assertTrue(allowed(("read",), "repeat_list"))

    def test_mcp_tools(self):
        names = {t["name"] for t in mcp.TOOLS}
        for n in ("hop_repeat_add", "hop_repeat_list", "hop_repeat_pause", "hop_repeat_resume",
                  "hop_repeat_remove", "hop_repeat_run"):
            self.assertIn(n, names)
        s = mcp._call(self.h, "hop_repeat_add", {"title": "t", "every": "hourly", "tz": "UTC"}, "w")
        self.assertEqual([x["id"] for x in mcp._call(self.h, "hop_repeat_list", {}, "w")], [s["id"]])
        self.assertFalse(mcp._call(self.h, "hop_repeat_pause", {"schedule_id": s["id"]}, "w")["enabled"])
        self.assertTrue(mcp._call(self.h, "hop_repeat_resume", {"schedule_id": s["id"]}, "w")["enabled"])
        self.assertEqual(mcp._call(self.h, "hop_repeat_run", {"schedule_id": s["id"]}, "w")["meta"]["schedule"],
                         s["id"])
        mcp._call(self.h, "hop_repeat_remove", {"schedule_id": s["id"]}, "w")
        self.assertEqual(self.h.repeat_list(), [])


if __name__ == "__main__":
    unittest.main()
