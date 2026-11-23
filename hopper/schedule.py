"""Repeat specs for recurring jobs: parse them and work out when one is next due.

A spec is one of:
  daily@07:00        every day at that local time
  weekdays@07:00     Monday to Friday
  mon,thu@09:30      the named days (mon tue wed thu fri sat sun)
  hourly             at the top of every hour
  15m, 2h, 1d        a plain interval (minutes, hours or days)

Clock times are wall-clock times in the schedule's own time zone, so a 07:00 job stays at
07:00 local when daylight saving starts or ends.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from .util import HopperError

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
USAGE = ("use daily@07:00, weekdays@07:00, a day list like mon,thu@09:30, hourly, "
         "or an interval such as 15m, 2h or 1d")

_CLOCK = re.compile(r"^(\d{1,2}):(\d{2})$")
_INTERVAL = re.compile(r"^(\d+)([mhd])$")
_UNITS = {"m": 60, "h": 3600, "d": 86400}


def parse_spec(spec) -> dict:
    """Validate a repeat spec. Returns {'kind', 'spec' (canonical), ...}; raises HopperError."""
    s = str(spec or "").strip().lower().replace(" ", "")
    bad = HopperError(f"not a repeat schedule: {spec!r} ({USAGE})")
    if s == "hourly":
        return {"kind": "hourly", "spec": "hourly"}
    m = _INTERVAL.match(s)
    if m:
        n = int(m.group(1))
        if n < 1:
            raise bad
        return {"kind": "interval", "spec": f"{n}{m.group(2)}", "seconds": n * _UNITS[m.group(2)]}
    when, at, clock = s.partition("@")
    c = _CLOCK.match(clock) if at else None
    if not c or not 0 <= int(c.group(1)) <= 23 or not 0 <= int(c.group(2)) <= 59:
        raise bad
    hh, mm = int(c.group(1)), int(c.group(2))
    if when == "daily":
        days = tuple(range(7))
    elif when == "weekdays":
        days = tuple(range(5))
    else:
        names = when.split(",")
        if not all(n in DAYS for n in names):
            raise bad
        days = tuple(sorted({DAYS.index(n) for n in names}))
        when = ",".join(DAYS[d] for d in days)
    return {"kind": "clock", "spec": f"{when}@{hh:02d}:{mm:02d}", "days": days, "hour": hh, "minute": mm}


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        raise HopperError(f"unknown time zone {name!r} (use a name like America/Chicago)") from None


def _valid(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return False
    return True


def local_zone_name() -> str:
    """This machine's IANA zone name: $TZ, else what /etc/localtime points at, else UTC."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            candidates.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        with open("/etc/timezone") as fh:
            candidates.append(fh.read().strip())
    except OSError:
        pass
    return next((c for c in candidates if c and _valid(c)), "UTC")


def next_run(spec, tz: str, after_ts: float) -> float:
    """The first time this spec is due strictly after `after_ts` (epoch seconds)."""
    p = parse_spec(spec)
    zi = zone(tz)
    if p["kind"] == "interval":
        return after_ts + p["seconds"]
    local = datetime.fromtimestamp(after_ts, zi)
    if p["kind"] == "hourly":
        ts = local.replace(minute=0, second=0, microsecond=0).timestamp() + 3600
        while ts <= after_ts:
            ts += 3600
        return ts
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        if day.weekday() not in p["days"]:
            continue
        ts = datetime.combine(day, dtime(p["hour"], p["minute"]), tzinfo=zi).timestamp()
        if ts > after_ts:
            return ts
    raise HopperError(f"no next run found for {spec!r}")   # unreachable: a week always holds a slot


def next_after(spec, tz: str, slot_ts: float, now_ts: float) -> float:
    """The first slot strictly after `now_ts`, given the slot that was just due.

    Clock and hourly specs are re-derived from the wall clock; intervals stay on the grid of
    the slot, so they don't drift by the time a tick runs late."""
    p = parse_spec(spec)
    if p["kind"] == "interval":
        step = p["seconds"]
        return slot_ts + step * (int((now_ts - slot_ts) // step) + 1)
    return next_run(spec, tz, now_ts)


def slot_key(ts: float, tz: str) -> str:
    """The slot as a local date-time with its UTC offset, e.g. 2026-11-24T07:00:00-0600."""
    return datetime.fromtimestamp(ts, zone(tz)).strftime("%Y-%m-%dT%H:%M:%S%z")


def fmt_local(ts: float | None, tz: str) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, zone(tz)).strftime("%a %Y-%m-%d %H:%M %Z")
