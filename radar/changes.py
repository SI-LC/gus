"""The log of changes to your roles, companies, news and people: data/changes.jsonl, one change to one field per line,
newest last, never edited.

Who made each change and why, with the value before and after, so an overwritten note is never lost and "what changed
since yesterday?" is one read. Only decisions and additions are logged, the things someone might want to take back, not
what an ad says or what a scan found.

A role's lines (its stage, the reason for skipping it, its note, its folder and a link, title or location you or Claude
changed) are appended beside jobs.json while it is locked, by the code that changes it: `server.update_job` (you in the
cockpit, Claude over MCP), triage's automatic skip and the scan, when it returns a closed role to new because its ad is back.

Companies, news and people are changed from many places: the cockpit, Claude's tools, a scan, and the research agent,
which edits the data files itself. So nothing there logs its own change. `watching` looks at the three files before
and after a piece of work and logs what differs, whoever did it and by whatever route. See docs/objects.md.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone

from contextlib import contextmanager
from pathlib import Path

from radar.paths import COMPANIES, EVENTS, JOBS, PEOPLE
from radar.schema import CHANGE_ACTORS, CHANGE_FIELDS, CHANGE_OBJECTS
from radar.store import read

ACTORS, FIELDS = CHANGE_ACTORS, CHANGE_FIELDS  # who may make a change, and the fields the log watches on a role
OBJECTS = CHANGE_OBJECTS  # what a line can be about; a line with no `object` is about a role
GUS = ("triage", "research", "scan")  # the actors that are Gus's own work



def log_of(jobs: Path = JOBS) -> Path:
    """The log beside the jobs store it records: data/changes.jsonl, or a test's own folder when it uses its own store."""
    return jobs.with_name("changes.jsonl")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def decisions(role: dict) -> dict:
    """The fields the log watches, as they are on a role now."""
    return {f: role.get(f) for f in FIELDS}


def diff(role_id: str, before: dict, after: dict, actor: str, reason: str | None = None, at: str | None = None) -> list[dict]:
    """One change for each watched field that differs. Missing and empty are the same: no change."""
    at = at or now()
    stamp = at.replace("-", "").replace(":", "").replace("+0000", "Z")[:15]
    out = []
    for f in FIELDS:
        old, new = before.get(f) or None, after.get(f) or None
        if old != new:
            c = {"id": f"chg_{stamp}_{secrets.token_hex(2)}", "at": at, "role": role_id, "field": f, "old": old, "new": new, "actor": actor}
            if reason:
                c["reason"] = reason
            out.append(c)
    return out


def append(changes: list[dict], jobs: Path = JOBS) -> None:
    """Add these to the log of this jobs store. Call it holding that store's lock, so lines arrive in the order made."""
    if not changes:
        return
    run = os.environ.get("GUS_RUN")  # the run under way (radar.runs): what Gus changes during it is that run's, what you or Claude change isn't
    if run:
        for c in changes:
            if c.get("actor") in GUS and not c.get("run"):
                c["run"] = run
    if getattr(_undoing, "id", None):  # you're taking something back: your lines say what, so it can't be taken back twice
        for c in changes:
            if c.get("actor") == "you":
                c.setdefault("undoes", _undoing.id)
                c.setdefault("reason", _undoing.reason)
    path = log_of(jobs)
    path.parent.mkdir(exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in changes))


def all_changes(jobs: Path = JOBS) -> list[dict]:
    """Every change, oldest first. A line that isn't whole (a write cut off by a power cut) is left out."""
    try:
        lines = log_of(jobs).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            c = json.loads(line)
        except ValueError:
            continue
        if isinstance(c, dict):
            out.append(c)
    return out


def when(text) -> datetime | None:
    """A time or a day (2026-11-14) as given, in UTC; None when it isn't one."""
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def find(since=None, until=None, actor=None, role_id=None, jobs: Path = JOBS) -> list[dict]:
    """The changes in this window, newest first. `since` left out is the last 24 hours."""
    start = when(since) if since else datetime.now(timezone.utc) - timedelta(days=1)
    end = when(until) if until else None
    out = []
    for c in all_changes(jobs):
        t = when(c.get("at"))
        if not t or t < start or (end and t >= end) or (actor and c.get("actor") != actor) or (role_id and c.get("role") != role_id):
            continue
        out.append((t, c))
    out.reverse()  # newest first, and among changes made in the same second, the last written first
    return [c for _t, c in sorted(out, key=lambda x: x[0], reverse=True)]


def named(changes: list[dict], roles: dict) -> list[dict]:
    """The same changes, each carrying what it's about, so they read without opening anything: a role's company and
    title, a company's name, the company and summary of a piece of news, a person's name and company."""
    other = [c for c in changes if c.get("object") in OBJECTS[1:]]
    events, people = (read(EVENTS, {}), read(PEOPLE, {})) if other else ({}, {})
    out = []
    for c in changes:
        obj, key = c.get("object") or "role", c.get("key")
        if obj == "role":
            r = roles.get(c.get("role")) or {}
            out.append({**c, "object": "role", "company": r.get("company"), "title": r.get("title")})
        elif obj == "company":
            out.append({**c, "company": key})
        elif obj == "event":
            e = events.get(key) or {}
            out.append({**c, "company": e.get("account"), "title": e.get("summary"), "type": e.get("type")})
        else:
            p = people.get(key) or {}
            out.append({**c, "company": p.get("company"), "title": p.get("name") or (c.get("new") if c.get("field") == "added" else None)})
    return out


# ---- taking a change back ----

UNDO_DAYS = 30  # how long Undo is offered
TAKEN_BACK_OF = 20  # the taken-back count looks at this many of the latest changes
_undoing = threading.local()


@contextmanager
def undoing(change_id: str, reason: str):
    """While this is open, every line logged as yours on this thread says which change it takes back."""
    _undoing.id, _undoing.reason = change_id, reason
    try:
        yield
    finally:
        _undoing.id = _undoing.reason = None


def about(c: dict) -> tuple:
    """What a line is about: a role, or a company, a piece of news or a person."""
    return (c.get("object") or "role", c.get("role") or c.get("key"))


class Undo:
    """Which lines of the log can still be taken back, and which have been. Read once from the whole log.

    Undo is for what Gus or Claude did, for UNDO_DAYS, while nothing later changed the same field of the same thing and
    the thing is still there. A `deleted` or `removed` line has nothing kept to put back."""

    def __init__(self, log: list[dict]):
        self.undone = {c["undoes"]: c.get("at") for c in log if c.get("undoes")}
        self.last, self.gone = {}, {}
        for i, c in enumerate(log):
            if c.get("undoes"):
                continue  # your taking-back is not a later change to it: its mark is `undone`
            self.last[(about(c), c.get("field"))] = i
            if c.get("field") in ("deleted", "removed"):
                self.gone[about(c)] = i
        self.at = {c.get("id"): i for i, c in enumerate(log)}
        self.cutoff = (datetime.now(timezone.utc) - timedelta(days=UNDO_DAYS)).isoformat(timespec="seconds")

    def can(self, c: dict) -> bool:
        i = self.at.get(c.get("id"))
        return bool(i is not None and c.get("actor") in (*GUS, "claude") and c.get("field") not in ("deleted", "removed")
                    and c.get("id") not in self.undone and (c.get("at") or "") >= self.cutoff
                    and self.last.get((about(c), c.get("field"))) == i and self.gone.get(about(c), -1) < i)


def taken_back(log: list[dict]) -> dict:
    """Of the latest things Gus did, and the latest Claude did, how many you took back."""
    undone = {c["undoes"] for c in log if c.get("undoes")}
    out = {}
    for who, actors in (("gus", GUS), ("claude", ("claude",))):
        latest = [c for c in log if c.get("actor") in actors and c.get("field") not in ("deleted", "removed")][-TAKEN_BACK_OF:]
        out[who] = {"of": len(latest), "undone": sum(c.get("id") in undone for c in latest)}
    return out


# ---- companies, news and people: what differs after a piece of work ----

def _company(c: dict) -> dict:
    from radar.accounts import tier
    t = tier(c)
    return {"removed": True if c.get("vetoed") else None, "status": c.get("status"), "tier": t if t in ("A", "B", "C") else None,
            "favourite": True if c.get("favourite") else None}


def _event(e: dict) -> dict:
    return {"dismissed": True if e.get("closed") else None, "type": e.get("type"), "summary": e.get("summary"), "date": e.get("date")}


def _person(p: dict) -> dict:
    return {"stage": p.get("stage") or "mapped", "note": p.get("note") or None}


# object: (the fields watched on it, what a new one's `added` line carries)
WATCHED = {"company": (_company, lambda c: c.get("status")), "event": (_event, lambda e: e.get("summary")), "person": (_person, lambda p: p.get("name"))}


def snapshot() -> dict:
    """The watched fields of every company, piece of news and person, as they are now. A `role:` event follows its role,
    which has its own lines, so it isn't news someone recorded."""
    files = {"company": read(COMPANIES, {}), "event": {k: e for k, e in read(EVENTS, {}).items() if not k.startswith("role:")},
             "person": read(PEOPLE, {})}
    return {obj: {k: (WATCHED[obj][0](r), WATCHED[obj][1](r)) for k, r in recs.items() if isinstance(r, dict)} for obj, recs in files.items()}


def compare(before: dict, after: dict, actor: str, reason: str | None = None, run: str | None = None, at: str | None = None) -> list[dict]:
    """One line for each thing added or removed, and for each watched field that differs on something that was there
    before. A company that was removed says only that: its status and tier went with it. So does one whose status changed
    into or out of a tier."""
    at = at or now()
    stamp = at.replace("-", "").replace(":", "").replace("+0000", "Z")[:15]
    out = []

    def line(obj, key, field, old, new):
        c = {"id": f"chg_{stamp}_{secrets.token_hex(2)}", "at": at, "object": obj, "key": key, "field": field, "old": old, "new": new, "actor": actor}
        out.append(c | ({"reason": reason} if reason else {}) | ({"run": run} if run else {}))

    for obj in OBJECTS[1:]:
        was, is_ = before.get(obj) or {}, after.get(obj) or {}
        for key, (fields, label) in is_.items():
            if key not in was:
                line(obj, key, "added", None, label)
                if fields.get("removed"):  # added only to say never add it again
                    line(obj, key, "removed", None, True)
            elif fields.get("removed") and not was[key][0].get("removed"):
                line(obj, key, "removed", None, True)
            else:
                old = was[key][0]
                for f, new in fields.items():
                    if old.get(f) != new and not (f == "tier" and old.get("status") != fields.get("status") and not (old.get(f) and new)):
                        line(obj, key, f, old.get(f), new)  # a tier that came or went with the status is said by the status
        for key, (_fields, label) in was.items():
            if key not in is_:
                line(obj, key, "deleted", label, None)
    return out


@contextmanager
def watching(actor: str, reason: str | None = None, run: str | None = None):
    """Log what this piece of work changed on your companies, news and people, as `actor`'s. A change someone else logged
    in the meantime (you in the cockpit while a run was going, or a part of the run with its own watch) isn't logged twice.
    Logging never breaks the work it watches."""
    try:
        start, before = now(), snapshot()
    except Exception:
        start = before = None
    try:
        yield
    finally:
        try:
            lines = compare(before, snapshot(), actor, reason, run) if before is not None else []
            if lines:
                seen = {(c.get("object"), c.get("key"), c.get("field"), json.dumps(c.get("new"), sort_keys=True))
                        for c in all_changes(JOBS) if c.get("object") and (c.get("at") or "") >= start}
                append([c for c in lines if (c["object"], c["key"], c["field"], json.dumps(c["new"], sort_keys=True)) not in seen], JOBS)
        except Exception:
            pass
