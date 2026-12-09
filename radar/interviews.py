"""After an interview: your notes on how it went, a thank-you drafted from them, and a check-in if it goes quiet.

Gus knows an interview happened from a calendar invite for that company whose end has passed, or because you said so on
the role. It drafts; you send. Nothing here messages anyone.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

from radar import ai
from radar.calendar_invites import MEETINGS
from radar.jobs import same_company
from radar.paths import JOBS, PROFILE, ROOT
from radar.store import locked, read

NUDGE_DAYS = 5  # quiet for this long after an interview and the thank-you gives way to a check-in
STALE_DAYS = 21  # after this an interview stops waiting for a follow-up
PROMPT = ROOT / "prompts" / "follow_up.md"
KINDS = {"thanks": "thank-you", "nudge": "check-in"}
SENT = {"thanks": "thanked", "nudge": "nudged"}
GONE = {"error": "That follow-up isn't waiting any more. Reload the page."}


def _now():
    return datetime.now(timezone.utc)


def _when(value) -> datetime | None:
    """A meeting's time, or a saved one: with a zone, without (taken as UTC) or a date alone (the end of that day)."""
    try:
        d = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if len(str(value)) <= 10:
        d = d.replace(hour=23, minute=59)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _held(job: dict, meetings: dict, today: datetime) -> tuple[list, bool]:
    """Every interview for this role that has happened, oldest first, and whether another is booked. Ones you've written
    about are on the role; an invite that has ended counts too, until then."""
    co, booked = same_company(job.get("company")), False
    held = {i["key"]: i for i in job.get("interviews") or [] if isinstance(i, dict) and i.get("key") and _when(i.get("at"))}
    for uid, m in meetings.items():
        if m.get("cancelled") or not co or same_company(m.get("account")) != co:
            continue
        start, end = _when(m.get("start")), _when(m.get("end") or m.get("start"))
        if start and start > today:
            booked = True
        elif end and uid not in held:
            held[uid] = {"key": uid, "at": end.isoformat(timespec="seconds")}
    return sorted(held.values(), key=lambda i: _when(i["at"])), booked


def waiting_for(job: dict, meetings: dict, today: datetime | None = None) -> dict | None:
    """The follow-up this role is waiting on, if any: a thank-you for the first few days after its latest interview, then
    a check-in, unless another interview is booked or you've said there's nothing to send."""
    today = today or _now()
    if job.get("stage") != "interviewing":
        return None
    held, booked = _held(job, meetings, today)
    if not held:
        return None
    last = held[-1]
    days = (today.date() - _when(last["at"]).astimezone(timezone.utc).date()).days
    phase = "thanks" if days < NUDGE_DAYS else "nudge"
    if last.get("done") or days > STALE_DAYS or last.get(SENT[phase]) or (phase == "nudge" and booked):
        return None
    return {"id": job.get("id"), "key": last["key"], "company": job.get("company"), "title": job.get("title"), "at": last["at"],
            "days": max(days, 0), "phase": phase, "debrief": last.get("debrief") or "", "draft": last.get(phase) or ""}


def waiting(jobs: dict, meetings: dict, today: datetime | None = None) -> list:
    """Every role waiting on a follow-up after an interview, the most recent interview first."""
    rows = [r for r in (waiting_for(dict(j, id=jid), meetings, today) for jid, j in jobs.items()) if r]
    return sorted(rows, key=lambda r: r["days"])


def write(job: dict, row: dict) -> str:
    """The draft for this follow-up, from your notes, the role's name and your profile. One small AI call."""
    profile = PROFILE.read_text(encoding="utf-8")[:6000] if PROFILE.exists() else ""
    days = row["days"]
    fills = {"KIND": KINDS[row["phase"]], "TITLE": job.get("title") or "", "COMPANY": job.get("company") or "",
             "WHEN": "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago",
             "DEBRIEF": row["debrief"], "PROFILE": profile}
    prompt = PROMPT.read_text(encoding="utf-8")
    for k, v in fills.items():
        prompt = prompt.replace("{{" + k + "}}", v)
    text = ai.run(prompt, task="quick", timeout=120)
    try:
        draft = json.loads(text[text.index("{"): text.rindex("}") + 1]).get("draft")
    except (ValueError, AttributeError):
        draft = None
    if not isinstance(draft, str) or not draft.strip():
        raise RuntimeError("the reply wasn't a draft")
    return draft.strip()[:3000]


def _no_draft(e: Exception) -> str:
    if isinstance(e, ai.LoginExpired):
        return "Your notes are saved. The Claude sign-in has expired, so there's no draft yet. Sign in again in Settings, AI"
    if isinstance(e, ai.BudgetReached):
        return f"Your notes are saved. {e}, so there's no draft yet"
    return "Your notes are saved, but Gus couldn't write the draft. Try again in a moment"


def act(body: dict, today: datetime | None = None) -> dict:
    """What you do about an interview, from the cockpit. `had`: you had one that no invite told Gus about. `debrief`: save
    your notes (`text`) and draft from them. `draft`: write the draft again. `sent`: you sent it. `done`: nothing to send,
    or you've heard back."""
    today, action, stamp = today or _now(), body.get("action"), _now().isoformat(timespec="seconds")
    meetings = read(MEETINGS, {})
    with locked(JOBS) as store:
        j = store.get(body.get("id"))
        if not j:
            return {"error": "Gus can't find that role any more. Reload the page."}
        if j.get("stage") != "interviewing":
            return {"error": "Move this role to Interviewing first"}
        row = waiting_for(dict(j, id=body["id"]), meetings, today)
        if action == "had":
            if row and row["days"] == 0 and not row["debrief"]:
                return {"ok": True, "key": row["key"]}  # pressed twice, or the invite got there first
            key = f"hand:{stamp}"
            j.setdefault("interviews", []).append({"key": key, "at": today.isoformat(timespec="seconds")})
            return {"ok": True, "key": key}
        if not row or row["key"] != body.get("key"):
            return GONE
        rec = next((i for i in j.setdefault("interviews", []) if i.get("key") == row["key"]), None)
        if rec is None:  # known from an invite until now
            rec = {"key": row["key"], "at": row["at"]}
            j["interviews"].append(rec)
        if action == "debrief":
            text = body.get("text")
            if not isinstance(text, str) or not text.strip():
                return {"error": "Write a line or two about how it went first"}
            rec["debrief"] = row["debrief"] = text.strip()[:4000]
        elif action == "sent":
            rec[SENT[row["phase"]]] = stamp
            return {"ok": True}
        elif action == "done":
            rec["done"] = stamp
            return {"ok": True}
        elif action != "draft" or not row["debrief"]:
            return {"error": "Gus doesn't know how to do that"}
        job = dict(j)
    try:  # outside the lock: it takes a few seconds, and scans write to the same file
        draft = write(job, row)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        return {"ok": True, "no_draft": _no_draft(e)}
    with locked(JOBS) as store:
        rec = next((i for i in (store.get(body["id"]) or {}).get("interviews") or [] if i.get("key") == row["key"]), None)
        if rec is None:
            return GONE
        rec[row["phase"]] = draft
    return {"ok": True, "draft": draft}
