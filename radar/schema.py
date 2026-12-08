"""What each object in data/ looks like, in one place, and a check that the files still match.

    python3 -m radar.schema check          # every record in data/: missing fields, bad stages, wrong types
    python3 -m radar.schema fields jobs    # the fields of one object

The prose version is docs/objects.md. Records may carry extra fields (the research agents add what
they find); the check only complains about what's required, what must be one of a fixed set, and
types that would break the code. The code scan runs it, so a drift between a prompt and the code
shows up before a deploy, not on the Pi.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from radar.paths import DATA

STR, INT, BOOL, LIST, DICT, NUM = str, int, bool, list, dict, (int, float)

JOB_STAGES = ["new", "shortlisted", "preparing", "applied", "interviewing", "closed", "skipped"]
JOB_SOURCES = ["board", "hn", "email", "x", "web", "adzuna", "jsearch", "manual"]
COMPANY_STATUS = ["candidate", "watched", "maybe", "rejected"]
TIERS = ["A", "B", "C"]
EVENT_TYPES = ["post_hiring", "role_posted", "leader_hire", "funding", "london_office", "launch", "mention"]
EVENT_SOURCES = ["signal", "agent", "job", "account", "move", "manual"]  # the prefix before ":" when there's an id
TEXT_KINDS = ["posting", "summary"]
PERSON_KINDS = ["product_leader", "hiring_manager", "peer_pm", "recruiter", "warm", "announcer"]
PERSON_STAGES = ["mapped", "contacted", "replied", "conversation", "referred", "closed"]
MOVE_STATUS = ["todo", "done", "skipped"]
# why you skipped a role, as the cockpit offers it: what you say here is what scoring got wrong
SKIP_REASONS = {"role": "Not my kind of role", "level": "Level", "domain": "Field", "location": "Location", "pay": "Pay",
                "in_play": "Already in play", "conflict": "Conflict", "company": "Don't want them", "recruiter": "Company not named"}
SKIP_ABOUT = {"The job": ["role", "level", "domain", "location", "pay"], "The company": ["in_play", "conflict", "company", "recruiter"]}  # how the cockpit groups them
SKIP_REASON_WAS = {"junior": "level", "senior": "level", "applied_before": "in_play"}  # older reasons: the next scan renames them
OUTCOMES = ["no_reply", "replied", "conversation", "interview", "referral", "not_now"]
SIGNAL_STATUS = ["new", "processed", "ignored"]

# name -> (file, key pattern, required fields, {field: type}, {field: allowed values})
OBJECTS = {
    "jobs": ("jobs.json", r"^[a-z]+:", ["company", "title", "url", "stage"],
             {"company": STR, "title": STR, "url": STR, "location": STR, "description": STR, "score": INT, "why": STR,
              "flags": LIST, "history": LIST, "contacts": DICT, "interviews": LIST, "note": STR, "folder": STR, "missed": INT, "also": DICT, "ref": STR, "pruned": STR,
              "source_url": STR, "link_kind": STR, "board": DICT, "same_advert": LIST,
              "location_from": STR, "location_was": STR, "location_checked": STR, "ai_link_tries": INT},
             {"stage": JOB_STAGES, "source": JOB_SOURCES, "found_via": JOB_SOURCES, "text_kind": TEXT_KINDS, "skip_reason": [*SKIP_REASONS, *SKIP_REASON_WAS]}),
    "companies": ("companies.json", r".", ["status"],
                  {"fit": NUM, "fit_why": STR, "source": STR, "signal": STR, "investors": LIST,
                   "product_leaders": LIST, "tier_locked": BOOL, "favourite": BOOL, "vetoed": BOOL, "reassess": BOOL,
                   "board_guess": DICT, "board_guess_rejected": LIST, "careers_url_broken": BOOL, "no_board": BOOL,
                   "website": STR, "website_locked": BOOL, "website_broken": BOOL, "website_checked": STR,
                   "signup_url": STR, "signup_checked": STR},
                  {"status": COMPANY_STATUS, "tier": TIERS}),
    "people": ("people.json", r"^[a-z0-9-]+@[a-z0-9-]+$", ["name", "company", "stage"],
               {"name": STR, "company": STR, "url": STR, "evidence": STR, "warm": BOOL, "past_companies": LIST,
                "history": LIST, "degree": INT, "note": STR},
               {"stage": PERSON_STAGES, "kind": PERSON_KINDS}),
    "events": ("events.json", r"^[a-z0-9-]+:[a-z_]+:|^role:", ["account", "type", "summary", "url", "date"],
               {"account": STR, "summary": STR, "url": STR, "date": STR, "source": STR, "job_id": STR},
               {"type": EVENT_TYPES}),
    "moves": ("moves.json", r"^\d{4}-W\d{2}:", ["week", "account", "person_id", "event_id", "why_now", "angle", "draft", "status"],
              {"event_id": STR, "draft": STR, "why_now": STR, "angle": STR, "teardown": DICT},
              {"status": MOVE_STATUS, "outcome": OUTCOMES + [None]}),
    "signals": ("signals.json", r".", ["source", "url", "status"], {"url": STR, "text": STR, "title": STR},
                {"status": SIGNAL_STATUS}),
}


def check_record(name: str, key: str, rec, companies: dict, people: dict, events: dict | None = None) -> list[str]:
    _, pattern, required, types, allowed = OBJECTS[name]
    if not isinstance(rec, dict):
        return ["not an object"]
    errs = [f"key {key!r} doesn't look like a {name[:-1]} id"] if not re.search(pattern, key) else []
    migrating = name == "moves" and isinstance(rec.get("signal"), dict) and rec["signal"].get("url")  # pre-events shape
    no_ad = name == "jobs" and rec.get("source") == "manual"  # a recruiter's role may have no public address
    errs += [f"missing {f}" for f in required if rec.get(f) in (None, "") and not (migrating and f == "event_id") and not (no_ad and f == "url")]
    for f, t in types.items():
        if rec.get(f) is not None and not isinstance(rec[f], t) or (t is INT and isinstance(rec.get(f), bool)):
            errs.append(f"{f} should be {getattr(t, '__name__', 'a number')}")
    for f, vals in allowed.items():
        if rec.get(f) not in (None, "") and rec[f] not in vals:
            errs.append(f"{f}={rec[f]!r} isn't one of {[v for v in vals if v]}")
    if name == "jobs" and rec.get("score") is not None and not 1 <= rec["score"] <= 10:
        errs.append("score must be 1-10")
    # a company's old `why_it_fits`, inline `events` or `pending_signals` aren't flagged: the next scan migrates them
    if name == "events":
        if rec.get("account") and companies and rec["account"] not in companies:
            errs.append(f"account {rec['account']!r} isn't in companies.json")
        if rec.get("url") and not re.match(r"https?://", str(rec["url"])):
            errs.append("url isn't a web link")
        if rec.get("date") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(rec["date"])):
            errs.append("date should be YYYY-MM-DD")
        if rec.get("source") and str(rec["source"]).split(":")[0] not in EVENT_SOURCES:
            errs.append(f"source should start with one of {EVENT_SOURCES}")
    if name == "people" and rec.get("company") and companies and rec["company"] not in companies:
        errs.append(f"company {rec['company']!r} isn't in companies.json")
    if name == "moves":
        if rec.get("account") not in companies:
            errs.append(f"account {rec.get('account')!r} isn't in companies.json")
        if rec.get("person_id") not in people:
            errs.append(f"person {rec.get('person_id')!r} isn't in people.json")
        if rec.get("event_id") and events is not None and rec["event_id"] not in events:
            errs.append(f"event {rec['event_id']!r} isn't in events.json")
    return errs


CHANGE_FIELDS = ["stage", "skip_reason", "note", "folder", "url", "title", "location"]  # on a role
CHANGE_OBJECTS = ["role", "company", "event", "person"]
CHANGE_OTHER_FIELDS = {"company": ["added", "removed", "deleted", "status", "tier", "favourite"],
                       "event": ["added", "deleted", "dismissed", "type", "summary", "date"],
                       "person": ["added", "deleted", "stage", "note"]}
CHANGE_ACTORS = ["you", "claude", "triage", "research", "scan"]


def check_changes(path: Path) -> list[str]:
    """The change log, line by line: each a whole object with an id, a time, what it's about (a role, or an `object` and
    its `key`), a field and who made it."""
    errs = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            c = json.loads(line)
        except ValueError:
            errs.append(f"line {n}: not valid JSON")
            continue
        if not isinstance(c, dict):
            errs.append(f"line {n}: not an object")
            continue
        obj = c.get("object") or "role"
        if obj not in CHANGE_OBJECTS:
            errs.append(f"line {n}: object={obj!r} isn't one of {CHANGE_OBJECTS}")
            continue
        fields = CHANGE_FIELDS if obj == "role" else CHANGE_OTHER_FIELDS[obj]
        errs += [f"line {n}: missing {f}" for f in ("id", "at", "role" if obj == "role" else "key", "field", "actor") if not c.get(f)]
        if c.get("field") and c["field"] not in fields:
            errs.append(f"line {n}: field={c['field']!r} isn't one of {fields}")
        if c.get("actor") and c["actor"] not in CHANGE_ACTORS:
            errs.append(f"line {n}: actor={c['actor']!r} isn't one of {CHANGE_ACTORS}")
        if c.get("actor") == "claude" and not c.get("reason") and obj == "role":
            errs.append(f"line {n}: a change by Claude needs a reason")
    return errs


RUN_KINDS = ["run", "scan", "sources", "catchup", "score", "links", "discover", "watchlist", "moves", "inbox"]


def check_runs(path: Path) -> list[str]:
    """The record of runs, line by line: each a whole object with an id, a kind, when it started and ended, and its counts."""
    errs = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            r = json.loads(line)
        except ValueError:
            errs.append(f"line {n}: not valid JSON")
            continue
        if not isinstance(r, dict):
            errs.append(f"line {n}: not an object")
            continue
        errs += [f"line {n}: missing {f}" for f in ("id", "kind", "at", "ended") if not r.get(f)]
        if r.get("kind") and r["kind"] not in RUN_KINDS:
            errs.append(f"line {n}: kind={r['kind']!r} isn't one of {RUN_KINDS}")
        errs += [f"line {n}: {f} should be a whole number" for f in ("steps", "changes") if not isinstance(r.get(f), int) or isinstance(r.get(f), bool)]
        if not isinstance(r.get("ok"), bool):
            errs.append(f"line {n}: ok should be true or false")
    return errs


def check(data: Path = DATA) -> dict[str, list[str]]:
    """{object: [problems]} for every data file that exists. Empty means all good."""
    loaded = {}
    for name, (file, *_) in OBJECTS.items():
        try:
            loaded[name] = json.loads((data / file).read_text())
        except FileNotFoundError:
            continue
        except ValueError as e:
            loaded[name] = e
    out = {}
    companies, people, events = loaded.get("companies"), loaded.get("people"), loaded.get("events")
    companies = companies if isinstance(companies, dict) else {}
    people = people if isinstance(people, dict) else {}
    events = events if isinstance(events, dict) else None
    for name, recs in loaded.items():
        if isinstance(recs, Exception):
            out[name] = [f"not valid JSON: {recs}"]
        elif not isinstance(recs, dict):
            out[name] = ["should be an object keyed by id"]
        else:
            errs = [f"{k}: {e}" for k, r in recs.items() for e in check_record(name, k, r, companies, people, events)]
            if errs:
                out[name] = errs
    if (data / "changes.jsonl").exists() and (errs := check_changes(data / "changes.jsonl")):
        out["changes"] = errs
    if (data / "runs.jsonl").exists() and (errs := check_runs(data / "runs.jsonl")):
        out["runs"] = errs
    return out


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "fields":
        file, _, required, types, allowed = OBJECTS[sys.argv[2]]
        print(f"data/{file}\n  required: {', '.join(required)}")
        for f, vals in allowed.items():
            print(f"  {f}: {' | '.join(str(v) for v in vals if v)}")
        typed = [f"{f} ({getattr(t, '__name__', 'number')})" for f, t in types.items()]
        print(f"  typed: {', '.join(typed)}")
        return
    problems = check()
    for name, errs in problems.items():
        print(f"{name}: {len(errs)} problem{'s' if len(errs) != 1 else ''}")
        for e in errs[:40]:
            print(f"  {e}")
    if problems:
        sys.exit(1)
    print("data files match docs/objects.md")


if __name__ == "__main__":
    main()
