"""The Gus cockpit: a tiny local web app over the data files.

    python3 -m radar.server                 # http://127.0.0.1:8484 (this machine only)
    python3 -m radar.server --host 0.0.0.0  # reachable on your network, e.g. on a Pi

If a cockpit token is set (Settings), every request needs ?t=<token> once (it's then kept
in a cookie). Use that whenever the cockpit is reachable from other devices.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from radar import boardhealth
from radar.companies import veto
from radar.jobs import NOT_CONFIRMED, PURSUING, location_unconfirmed, role_key, same_company
from radar.matching import role_type, where
from radar.paths import COMPANIES, DATA, JOBS, PROFILE, ROOT, SIGNALS, WATCHLIST
from radar.schema import JOB_STAGES, OUTCOMES, PERSON_STAGES, SKIP_ABOUT, SKIP_REASON_WAS, SKIP_REASONS
from radar import changes, evals, firstrun, interviews, links, runs, service, settings, sources, usage
from radar.settings import secret
from radar.store import locked, read

CLI_HOSTS: set = set()
PAGE = ROOT / "radar" / "cockpit.html"
MAX_BODY = 5_000_000
STATIC = {"/icon.svg": ("icon.svg", "image/svg+xml"), "/icon-32.png": ("icon-32.png", "image/png"), "/icon-180.png": ("icon-180.png", "image/png"),
          "/icon-512.png": ("icon-512.png", "image/png"), "/apple-touch-icon.png": ("icon-180.png", "image/png"),
          "/favicon.ico": ("icon-32.png", "image/png"), "/cockpit.css": ("cockpit.css", "text/css; charset=utf-8"),
          "/ui-kit.html": ("ui-kit.html", "text/html; charset=utf-8")}  # the cockpit's parts, for whoever builds a screen: made-up data only
MANIFEST = json.dumps({"name": "Gus", "short_name": "Gus", "start_url": "/", "display": "standalone",
                       "background_color": "#08090a", "theme_color": "#08090a",
                       "icons": [{"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
                                 {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]}).encode()
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; connect-src 'self'; img-src 'self'; manifest-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
RUN_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d-\d\d-\d\dZ")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")



def last_agent_run():
    """The newest time in the run file names. Names start with different words, so sorting them gives the wrong one."""
    times = [m.group() for p in (DATA / "runs").glob("*.md") if (m := RUN_TIME.search(p.name))]
    if not times:
        return None
    day, clock = max(times).split("T")
    return f"{day}T{clock.replace('-', ':')}"


def state():
    watched = links.watched()
    unread = boardhealth.unread()
    raw_jobs = read(JOBS, {})  # read once: with every description in it, it's the biggest file there is
    cfg = settings.load()
    places, kinds = settings.groups(cfg.get("where_groups")), settings.groups(cfg.get("role_kinds"))
    unsure = {jid for jid, j in raw_jobs.items() if location_unconfirmed(j)}  # a job site's "UK": filed apart, not under UK
    jobs = [{**{k: v for k, v in j.items() if k != "description"}, "where": NOT_CONFIRMED if j.get("id") in unsure else where(j.get("location"), places),
             "location_unconfirmed": j.get("id") in unsure, "role_type": role_type(j.get("title"), kinds),
             "co": role_key(j)[0], "tk": role_key(j)[1],  # the same employer, and the same title, however each ad spells them
             "can_watch": bool(j.get("board")) and same_company(j.get("company")) not in watched} for j in raw_jobs.values()]
    signals = read(SIGNALS, {})
    beats = (DATA / "heartbeat.log").read_text().split() if (DATA / "heartbeat.log").exists() else []
    from radar import accounts as A, events as E
    from radar.network import distances, summary as net_summary
    companies, people, moves = read(COMPANIES, {}), read(A.PEOPLE, {}), read(A.MOVES, {})
    stored_events = read(A.EVENTS, {})
    dist = distances(people)
    accts = []
    for name, c in companies.items():
        t = A.tier(c)
        if t == "-":
            continue
        ev = A.events(name, stored=stored_events)
        touched = A.last_touch(name, moves)
        accts.append({"name": name, "tier": t, "tier_locked": bool(c.get("tier_locked")), "fit": c.get("fit"),
                      "why": c.get("fit_why"), "product": c.get("product"), "london": c.get("london"),
                      "stage": c.get("stage"), "board": c.get("board"), "board_broken": c.get("board_broken"),
                      "board_unread_days": (unread.get(name) or {}).get("days") if c.get("board_broken") else None,
                      "added": c.get("added"), "previous_fit": c.get("previous_fit"), "favourite": bool(c.get("favourite")),
                      "events": ev[:6], "fresh": sum(e["fresh"] for e in ev),
                      "careers_url_broken": bool(c.get("careers_url_broken")),
                      "website": c.get("website"), "website_broken": bool(c.get("website_broken")),
                      "last_contacted": str(touched) if touched else None})
    guesses = [{"name": n, **c["board_guess"]} for n, c in companies.items() if c.get("board_guess") and not c.get("vetoed")]
    chosen = lambda c: bool(c.get("favourite") or c.get("tier_locked"))
    boardless = sorted(({"name": n, "tier": None if A.tier(c) == "-" else A.tier(c), "watched": c.get("status") == "watched",
                         "favourite": bool(c.get("favourite")), "product": c.get("product"), "careers_url": c.get("careers_url"),
                         "careers_url_broken": bool(c.get("careers_url_broken")), "careers_checked": c.get("careers_checked"),
                         "guess_checked": c.get("guess_checked"), "guess": c.get("board_guess"), "no_board": bool(c.get("no_board"))}
                        for n, c in boardhealth.boardless(companies).items()),  # the ones you chose first, then by tier, then the ones Gus is still weighing up
                       key=lambda r: (not chosen(companies[r["name"]]), not r["watched"], r["tier"] or "Z", r["name"].lower()))
    shown = sorted(moves.values(), key=lambda m: m.get("created", ""), reverse=True)[:60]
    for m in shown:  # the event a move is built on, as it is now
        ev = stored_events.get(m.get("event_id") or "")
        m["signal"] = {k: ev.get(k) for k in ("type", "summary", "url", "date")} if ev else m.get("signal") or {}
    return {
        "setup": firstrun.setup_state(),
        "demo": (DATA / "demo").exists(),  # a made-up search (evals/demo.py): the cockpit says so
        "places": list(dict.fromkeys([p[0] for p in places] + ([NOT_CONFIRMED] if any(j["where"] == NOT_CONFIRMED and j.get("stage") == "new" for j in jobs) else []))),
        "home_place": settings.home_place(places),  # the place Pipeline marks roles in
        "kinds": list(dict.fromkeys(k[0] for k in kinds)),
        "kind_default": kinds[-1][0] if kinds else "",
        "jobs": jobs,
        "accounts": accts,
        "events": sorted((E.decorate(dict(e, id=eid)) for eid, e in stored_events.items()),
                         key=lambda e: (not e["fresh"], -e["strength"], e["age_days"] if e["age_days"] is not None else 999)),
        "board_guesses": guesses,
        "boardless": boardless,
        "websites": {role_key({"company": n})[0]: c["website"] for n, c in companies.items() if c.get("website") and not c.get("vetoed")},
        "people": {pid: dict(p, id=pid, distance=dist[pid]) for pid, p in people.items()},
        "moves": shown,
        "week": A.week_id(),
        "funnel": A.funnel(jobs=raw_jobs, companies=companies, stored=stored_events),
        "network": net_summary(),
        "running": list(service.status()["running"]),
        "follow_ups": follow_ups(raw_jobs, people, moves),
        "after_interviews": interviews.waiting(raw_jobs, read(DATA / "meetings.json", {})),
        "progress": service.status()["progress"],
        "last_runs": service.status()["last"],
        "ai": ai_state(),
        "scoring": {**evals.state(raw_jobs), "nightly": service.status()["enabled"]},  # the scoring check: what's left to mark, and what the last check found
        "meetings": sorted((dict(m, id=k) for k, m in read(DATA / "meetings.json", {}).items()
                            if not m.get("cancelled") and str(m.get("start", "")) >= now()[:10]), key=lambda m: str(m.get("start")))[:20],
        "usage": {**usage.summary(), "daily_limit": settings.daily_limit()},
        "labels": {"events": E.LABEL, "event_types": E.TYPES, "outcomes": OUTCOMES, "person_stages": PERSON_STAGES, "skip_reasons": SKIP_REASONS, "skip_about": SKIP_ABOUT, "skip_reason_was": SKIP_REASON_WAS,
                   "role_stages": JOB_STAGES},
        "health": {
            "last_scan": next((b for b in reversed(beats) if "T" in b), None),
            "signals_waiting": sum(1 for l in signals.values() if l.get("status") == "new"),
            "board_errors": read(DATA / "board_errors.json", {}),
            "board_unread": {n: u["days"] for n, u in unread.items()},
            "board_unread_days": boardhealth.UNREAD_DAYS,
            "board_trend": boardhealth.trend(),
            "board_history": [{"day": d, "unread": len(r.get("unread", []))} for d, r in sorted(read(boardhealth.HISTORY, {}).items())][-30:],
            "no_board": dict(zip(("all", "watched"), boardhealth.without_board(companies))),
            "feed_errors": read(DATA / "feed_errors.json", {}),
            "x": read(DATA / "x_state.json", {}),
            "sources": sources.status(),
            "last_agent_run": last_agent_run(),
            "last_research": runs.last_research(),
            "taken_back": changes.taken_back(changes.all_changes(JOBS)),
            "boards": len(watched),
            "claude": mcp_status(),
        },
    }


COMPRESS_FROM = 1024  # bytes: under this, gzip saves nothing worth the work
BUILT = {"key": None, "at": 0.0, "body": b"", "zipped": b"", "tag": ""}
BUILT_FOR = 300  # seconds a built answer may be reused, whatever the files say: the limit on anything the key below doesn't know about
_building = threading.Lock()


def state_key():
    """Everything /api/state is built from, cheaply: each data and settings file as it is on disk, the day, and what's running.

    A file saved through radar.store is a new file (written beside the old one, then swapped in), so its number changes
    even when its size and time don't. Anything state() reads that isn't under data/ or listed here has to be added."""
    def stamp(path):
        try:
            st = os.stat(path)
            return (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return (str(path), None)
    try:
        files = sorted(stamp(e.path) for e in os.scandir(DATA))  # data/runs is one of them: it changes when a run is added
    except OSError:
        files = []
    files += [stamp(p) for p in (evals.ROLES, evals.LABELS, evals.RUNS)]  # a folder down, so the scan above doesn't see them change
    files += [stamp(p) for p in (settings.DEFAULTS, settings.USER, settings.SECRETS, WATCHLIST, PROFILE, firstrun.EXAMPLE)]
    with service._lock:
        jobs = json.dumps([service.running, service.last, service.progress], sort_keys=True, default=str)
    return (tuple(files), str(datetime.now().date()), now()[:10], jobs, bool(firstrun.RUN["saved"]),
            tuple(os.environ.get(v) for v in settings.ENV.values()))


def state_answer():
    """/api/state ready to send: (bytes, the same gzipped, a tag naming this exact answer).

    Built again only when something it's made from has changed. The tag is a hash of the answer itself, so a page that
    already holds this answer is told so (304) instead of being sent it again."""
    with _building:  # two requests at once (a refresh crossing a click) build it once
        key = state_key()
        if key != BUILT["key"] or time.monotonic() - BUILT["at"] > BUILT_FOR or service.running:
            body = json.dumps(state(), ensure_ascii=False).encode()
            BUILT.update(key=key, at=time.monotonic(), body=body, zipped=gzip.compress(body, 6),
                         tag='"' + hashlib.sha256(body).hexdigest()[:32] + '"')
        return BUILT["body"], BUILT["zipped"], BUILT["tag"]


def settings_payload():
    from radar.feeds import SUGGESTED, all_feeds
    return {
        "schema": [dict(zip(("key", "label", "type", "group", "help"), r)) for r in settings.SCHEMA],
        "values": settings.load(),
        "providers": settings.PROVIDERS,
        "models": settings.CLAUDE_MODELS,
        "model_versions": usage.model_versions(),
        "secret_keys": {k: {"label": l, "help": h} for k, (l, h) in settings.SECRET_KEYS.items()},
        "secrets": settings.secrets_masked(),
        "feeds": [{k: f[k] for k in ("name", "url", "kind", "enabled")} for f in all_feeds()],
        "suggested": [{"name": n, "url": u, "kind": k} for n, u, k in SUGGESTED],
        "run": service.status(),
        "sources": sources.status(),
        "claude": mcp_status(),
    }


def mcp_status():
    from radar import mcp
    return mcp.status()


def allowed_hosts() -> set:
    """Names this cockpit answers to: this machine, its hostname, and your Cockpit address setting."""
    names = {"localhost", "127.0.0.1", "::1", socket.gethostname().lower(), socket.gethostname().split(".")[0].lower()}
    names |= {f"{n}.local" for n in list(names) if "." not in n and n != "localhost"}
    url = settings.load().get("cockpit_url") or ""
    if url:
        names.add((urlparse(url if "//" in url else "//" + url).hostname or "").lower())
    return names | set(CLI_HOSTS)


KIND_REASON = {"hiring_manager": "Likely hiring manager for this role", "product_leader": "Leads product in this area",
               "recruiter": "Recruits for this company", "peer_pm": "A PM here who can tell you about the team and may introduce you",
               "warm": "You already know them", "announcer": "Posted about hiring here"}
KIND_ORDER = list(KIND_REASON)
FOLLOW_UP_DAYS = 21
MAX_PER_ROLE = 3


def follow_ups(jobs: dict, people: dict, moves: dict, today=None) -> list:
    """Applied roles, with the people worth contacting about each and why. No AI."""
    today = today or datetime.now(timezone.utc)
    busy = {m.get("person_id") for m in moves.values() if m.get("status") in ("todo", "done")}
    out = []
    for j in jobs.values():
        if j.get("stage") != "applied":
            continue
        applied = next((h["at"] for h in reversed(j.get("history") or []) if h.get("stage") == "applied"), j.get("first_seen"))
        try:
            age = (today - datetime.fromisoformat(applied)).days
        except (TypeError, ValueError):
            age = None
        if age is not None and age > FOLLOW_UP_DAYS:
            continue
        done = set(j.get("contacts") or {})
        who = [dict(p, id=pid) for pid, p in people.items() if p.get("company") == j.get("company")
               and p.get("stage", "mapped") == "mapped" and pid not in done and pid not in busy]
        who.sort(key=lambda p: (not p.get("warm"), KIND_ORDER.index(p["kind"]) if p.get("kind") in KIND_ORDER else 99))
        contacts = [{"id": p["id"], "name": p.get("name"), "role": p.get("role"), "url": p.get("url"), "platform": p.get("platform"),
                     "reason": KIND_REASON.get(p.get("kind"), "Works at this company"), "evidence": p.get("evidence"),
                     "confidence": p.get("confidence")} for p in who[:MAX_PER_ROLE]]
        anyone = any(p.get("company") == j.get("company") for p in people.values())
        if contacts or not (done or anyone):  # nothing left to do once someone's been contacted
            out.append({"id": j["id"], "company": j.get("company"), "title": j.get("title"), "days": age, "contacts": contacts})
    return sorted(out, key=lambda r: (r["days"] is None, r["days"] or 0))


def ai_state():
    """Whether AI runs can happen right now, so the cockpit can say so instead of looking broken."""
    limit, spent = settings.daily_limit(), usage.today_cost()  # a limit of None is no limit
    from radar import ai
    expired = ai.login_expired() if settings.load().get("ai_provider", "claude_subscription") == "claude_subscription" else None
    plan = ai.limit_reached()  # Claude's own limit, on your plan or your API credit: not the one you set here
    reason = "off" if limit == 0 else "signed_out" if expired else "plan_limit" if plan else "limit" if limit is not None and spent >= limit else None
    return {"limit": limit, "spent": round(spent, 2), "paused": reason, "signed_out_since": (expired or {}).get("since"),
            "plan_limit": {"since": plan.get("since"), "says": plan.get("says")} if plan else None,
            "on_plan": settings.load().get("ai_provider", "claude_subscription") == "claude_subscription"}


def role_contact(body):
    """You messaged a person about a role: record it on the role, their move and their stage."""
    from radar import accounts as A
    job_id, pid, sent = body.get("id"), body.get("person_id"), bool(body.get("sent", True))
    if pid not in read(A.PEOPLE, {}):
        return {"error": "No such person"}
    with locked(JOBS) as store:
        j = store.get(job_id)
        if not j:
            return {"error": "Gus can't find that role any more. Reload the page."}
        contacts = j.setdefault("contacts", {})
        if sent:
            contacts.setdefault(pid, now())
        else:
            contacts.pop(pid, None)
    with locked(A.MOVES) as moves:
        for m in moves.values():
            if m.get("person_id") != pid:
                continue
            if sent and m.get("status") == "todo":
                m.update(status="done", done_at=now())
            elif not sent and m.get("status") == "done" and not m.get("outcome"):
                m.update(status="todo", done_at=None)
    with locked(A.PEOPLE) as people:
        p = people[pid]
        if sent and p.get("stage", "mapped") == "mapped":
            p["stage"] = "contacted"
            p.setdefault("history", []).append({"stage": "contacted", "at": now()})
        elif not sent and p.get("stage") == "contacted":
            p["stage"] = "mapped"
            p.setdefault("history", []).append({"stage": "mapped", "at": now()})
    return {"ok": True}


def update_event(body):
    """Record something that happened at an account by hand, correct it, or dismiss it. Nothing is deleted: a move may cite it."""
    from radar import events as E
    if not body.get("id"):
        if body.get("account") not in read(COMPANIES, {}):
            return {"error": "Gus can't find that company any more. Reload the page."}
        try:
            eid = E.add(str(body["account"]), str(body.get("type") or ""), str(body.get("summary") or ""),
                        str(body.get("url") or ""), str(body.get("date") or ""))
        except ValueError as e:
            return {"error": str(e)}
        return {"ok": True, "id": eid}
    with locked(E.EVENTS) as events:
        e = events.get(body.get("id"))
        if not e:
            return {"error": "No such event"}
        if body.get("type") in E.TYPES:
            e["type"] = body["type"]
        if "summary" in body:
            e["summary"] = str(body["summary"] or "").strip()[:300]
        if body.get("date"):
            d = E.parse_date(body["date"])
            if not d:
                return {"error": "Needs a real date"}
            e["date"] = str(d)
        if "dismissed" in body:  # a dismissed event stops counting, like a role whose ad closed
            if e.get("type") == "role_posted" and e.get("job_id"):
                return {"error": "This follows the role: skip the role instead"}
            if body["dismissed"]:
                e["closed"] = now()[:10]
            else:
                e.pop("closed", None)
    return {"ok": True, "id": body["id"]}


def update_move(body):
    """Mark a move done or skipped, record what came of it, or edit its draft. The person's stage follows the move."""
    from radar import accounts as A
    with locked(A.MOVES) as moves:
        m = moves.get(body.get("id"))
        if not m:
            return {"error": "No such move"}
        if body.get("status") in ("todo", "done", "skipped"):
            m["status"] = body["status"]
            m["done_at"] = now() if body["status"] == "done" else None
        if body.get("outcome") in OUTCOMES + [None]:
            m["outcome"], m["outcome_at"] = body.get("outcome"), now()
        if "draft" in body:
            m["draft"] = str(body["draft"])[:3000]
        pid, status, outcome = m["person_id"], m["status"], m.get("outcome")
    with locked(A.PEOPLE) as people:
        p = people.get(pid)
        if p:
            order = PERSON_STAGES
            target = {"replied": "replied", "conversation": "conversation", "interview": "conversation",
                      "referral": "referred"}.get(outcome) or ("contacted" if status == "done" else None)
            if target and order.index(target) > order.index(p.get("stage", "mapped")):
                p["stage"] = target
                p.setdefault("history", []).append({"stage": target, "at": now()})
    return {"ok": True}


def update_person(body):
    """Add a person by hand (a name and no id), or change the stage, note or LinkedIn degree of one Gus has."""
    from radar import accounts as A
    created = None
    if not body.get("id") and body.get("name"):
        try:
            body["id"], created = A.add_person(*(str(body.get(k) or "") for k in ("name", "company", "role", "url", "kind", "evidence")))
        except ValueError as e:
            return {"error": str(e)}
    with locked(A.PEOPLE) as people:
        p = people.get(body.get("id"))
        if not p:
            return {"error": "No such person"}
        if body.get("stage") in PERSON_STAGES:
            p["stage"] = body["stage"]
            p.setdefault("history", []).append({"stage": body["stage"], "at": now()})
        if "note" in body:
            p["note"] = str(body["note"])[:2000]
        if "degree" in body:  # what LinkedIn shows on their profile
            d = body["degree"]
            if d in (1, 2, 3):
                p["degree"], p["via"] = d, str(body.get("via") or "")[:80].strip()
                p["degree_at"] = now()
            else:
                for k in ("degree", "via", "degree_at"):
                    p.pop(k, None)
    if body.get("stage") == "mapped":  # "Not contacted": forget every message logged to them, as Undo does for one role
        with locked(JOBS) as store:
            for j in store.values():
                (j.get("contacts") or {}).pop(body["id"], None)
        with locked(A.MOVES) as moves:
            for m in moves.values():
                if m.get("person_id") == body["id"] and m.get("status") == "done" and not m.get("outcome"):
                    m.update(status="todo", done_at=None)
    return {"ok": True, "id": body["id"]} | ({"created": created} if created is not None else {})


def update_account(body):
    """Set an account's tier yourself, mark it as one you love, or give it its website. A website you set, or clear, is yours:
    Gus never replaces it."""
    site = None
    if "website" in body:
        site = str(body.get("website") or "").strip()
        if site and not re.match(r"https?://", site):
            site = "https://" + site
        if site and not re.fullmatch(r"https?://[a-z0-9.-]+\.[a-z]{2,}(?::\d+)?(?:/\S*)?", site, re.I):
            return {"error": "That doesn't look like a web address, like acme.com"}
    with locked(COMPANIES) as companies:
        c = companies.get(body.get("name"))
        if not c:
            return {"error": "Gus can't find that company any more. Reload the page."}
        if body.get("tier") in ("A", "B", "C"):
            c["tier"], c["tier_locked"] = body["tier"], True
        if "favourite" in body:
            c["favourite"] = bool(body["favourite"])
        if site is not None:
            c.pop("website_broken", None)
            c["website_locked"] = True
            if site:
                c["website"] = site
            else:
                c.pop("website", None)
    return {"ok": True}


def add_company(body):
    """Add a company to watch from the cockpit: find its job board the way `radar.resolve --add` does, then make it an account.
    Without a public board it's still an account, with no board until the watchlist agent or you find one."""
    name = " ".join(str(body.get("name") or "").split())[:80]
    careers = str(body.get("careers") or "").strip() or None
    if not name:
        return {"error": "Needs a company name"}
    if careers and not re.match(r"https?://", careers):
        return {"error": "The careers address needs to start with http"}
    if name.lower() in {n.lower() for n in read(COMPANIES, {})} or same_company(name) in links.watched():
        return {"error": f"{name} is already on your list"}
    hit = watch_company(name, careers)
    return {"ok": True, "name": name, "board": f"{hit[0]}:{hit[1]}" if hit else None, "open_roles": hit[2] if hit else 0}


def find_board(body):
    """Look for one company's job board now, for "Look again" on a company without one. With an address (its careers page, or
    the board itself) Gus reads that and watches the board it names. Without one, or when the address names no board, it tries
    the company's name, and a board found that way waits for you to say it's theirs."""
    from radar import resolve
    name, address = str(body.get("name") or ""), "".join(str(body.get("address") or "").split())
    rec = read(COMPANIES, {}).get(name)
    if rec is None:
        return {"error": "Gus can't find that company any more. Reload the page."}
    if address and not re.match(r"https?://", address):
        address = "https://" + address
    kind, hit = resolve.look_again(name, rec, address or None)  # network, outside the lock
    board = f"{hit[0]}:{hit[1]}" if hit else None
    if kind == "board":
        resolve.add_board(name, hit[0], hit[1])
    with locked(COMPANIES) as companies:
        c = companies.get(name)
        if c is None:
            return {"error": "Gus can't find that company any more. Reload the page."}
        if address:
            c["careers_url"] = address
            c.pop("careers_url_broken", None)
        c.pop("no_board", None)  # asking Gus to look says there may be one after all
        if kind == "board":
            c["board"] = board
            c.pop("board_guess", None)
        else:
            c["guess_checked"] = now()[:10]
            if hit:
                c["board_guess"] = resolve.guess_record(hit, now()[:10])
    return {"ok": True, "found": kind if hit else None, "board": board, "open_roles": hit[2] if hit else 0}


def set_no_board(body):
    """You've looked and this company has no job board to find, or you've changed your mind. Gus stops guessing at one and
    stops counting the company as unread. Its news, its people and reading its careers page carry on."""
    with locked(COMPANIES) as companies:
        c = companies.get(str(body.get("name") or ""))
        if c is None:
            return {"error": "Gus can't find that company any more. Reload the page."}
        if body.get("none", True):
            c["no_board"] = True
            c.pop("board_guess", None)
        else:
            c.pop("no_board", None)
    return {"ok": True}


def watch_company(name, careers=None):
    """Make a company an account and watch its public job board, if it has one Gus can find. Returns (ats, slug, open roles) or None.
    Nobody looks at this board before it's watched, so only its careers address or its whole name will do. A board that matches
    part of the name is left for the full run, which offers it under Needs a look."""
    from radar import resolve
    from radar import websites
    hit = resolve.resolve(name, careers, as_written=True)  # network, outside the lock
    if hit:
        resolve.add_board(name, hit[0], hit[1])
    site = websites.find(name, {"board": f"{hit[0]}:{hit[1]}" if hit else None, "careers_url": careers})
    with locked(COMPANIES) as companies:
        c = companies.setdefault(name, {})
        c.setdefault("status", "watched")
        c.setdefault("added", now()[:10])
        c.setdefault("source", "manual")
        if careers:
            c["careers_url"] = careers
        if hit:
            c["board"] = f"{hit[0]}:{hit[1]}"
        if site and not c.get("website_locked"):
            c["website"], c["website_checked"] = site, now()[:10]
    return hit


def clean_folder(value):
    """(folder, problem). A web link or a path on your computer: it lives in data/ only, never in the repo."""
    folder = str(value or "").strip()
    if "\n" in folder or len(folder) > 2000:
        return None, "That doesn't look like a folder path or link"
    if "://" in folder and not folder.lower().startswith(("https://", "http://")):
        return None, "Use a web link starting with https://, or a folder path"
    return folder, None


MAX_DESCRIPTION = 60_000
START_STAGES = [s for s in JOB_STAGES if s not in ("closed", "skipped")]


def add_job(body):
    """Add a role by hand: one a recruiter brought you, say, with no public ad for a scan to find. It starts shortlisted
    unless you say otherwise, and belongs to its company's account. A company new to Gus is added the way "Add a company"
    adds one: its public job board is looked for there and then (surer with its `careers` address) and watched, so its
    other roles arrive with the next scan. The role is scored like any other, and is never skipped by its score or closed because a board stopped listing it."""
    from radar import jobs as J
    line = lambda k, n: " ".join(str(body.get(k) or "").split())[:n]
    company, title, location = line("company", 80), line("title", 200), line("location", 120)
    url, stage = str(body.get("url") or "").strip(), body.get("stage") or "shortlisted"
    careers = str(body.get("careers") or "").strip() or None
    if not company or not title:
        return {"error": "Needs a company and a title"}
    if url and not re.match(r"https?://\S+$", url):
        return {"error": "The link needs to start with http"}
    if careers and not re.match(r"https?://", careers):
        return {"error": "The careers address needs to start with http"}
    if stage not in START_STAGES:
        return {"error": f"The stage must be one of: {', '.join(START_STAGES)}"}
    folder, problem = clean_folder(body.get("folder"))
    if problem:
        return {"error": problem}
    same = lambda n: n.lower() == company.lower() or (same_company(n) and same_company(n) == same_company(company))
    company = next((n for n in read(COMPANIES, {}) if same(n)), company)  # the account's own spelling, so the role is found under it
    role = {"id": J.manual_id(company, title), "company": company, "title": title, "url": url, "location": location,
            "description": str(body.get("description") or "").strip()[:MAX_DESCRIPTION], "text_kind": "posting", "posted": None}
    with locked(JOBS) as store:
        if (have := J.find_match(store, role)) is not None:
            j = store[have]
            return {"error": f"Gus has this role already: {j.get('title')} at {j.get('company')}", "id": have}
        role.update(first_seen=now(), last_seen=now(), stage=stage, history=[{"stage": stage, "at": now()}], score=None, why=None, source="manual")
        if folder:
            role["folder"] = folder
        if body.get("note"):
            role["note"] = str(body["note"])[:2000]
        store[role["id"]] = role
    new_account = company not in read(COMPANIES, {})
    hit = watch_company(company, careers) if new_account else None  # the role is saved by now, whatever the lookup finds
    return {"ok": True, "id": role["id"], "new_account": new_account, "board": f"{hit[0]}:{hit[1]}" if hit else None,
            "open_roles": hit[2] if hit else 0, "job": {k: v for k, v in role.items() if k != "description"}}


def ads_closed(store: dict) -> list[dict]:
    """The roles you're pursuing whose ads have closed: what "Finish closed ads" in Pipeline offers to move."""
    return [j for j in store.values() if j.get("ad_closed") and j.get("stage") in PURSUING]


def finish_closed(body, actor="you", why=None):
    """Move the roles you're pursuing whose ads have closed to closed (Finished), in one go. Only the ids sent, which are
    the ones the asker was shown, and of those only the ones whose ad is still closed and that are still being pursued: a
    role that changed while they were deciding stays where it is, and is counted in `left`."""
    ids = [i for i in (body.get("ids") if isinstance(body.get("ids"), list) else []) if isinstance(i, str)]
    if not ids:
        return {"error": "Say which roles to move"}
    with locked(JOBS) as store:
        can = {j["id"] for j in ads_closed(store)}
        moved = []
        for jid in dict.fromkeys(ids):
            if jid not in can:
                continue
            j = store[jid]
            before = changes.decisions(j)
            edit_job(j, {"stage": "closed"})
            changes.append(changes.diff(jid, before, changes.decisions(j), actor, why), JOBS)
            moved.append({k: v for k, v in j.items() if k != "description"})
    return {"ok": True, "moved": moved, "left": len(set(ids)) - len(moved)}


DETAILS = {"title": 200, "location": 120}
# The requests that can change a company, a piece of news or a person
LOGGED = {"/api/account", "/api/company/add", "/api/company/veto", "/api/company/board", "/api/company/find-board", "/api/company/no-board", "/api/event", "/api/person", "/api/move",
          "/api/role-contact", "/api/job/add", "/api/watch"}


def get_job(jid):
    """One role with everything on it, its description included: /api/state leaves that out, as it's most of the file."""
    j = read(JOBS, {}).get(jid)
    return {"ok": True, "job": j} if j else {"error": "Gus can't find that role any more. Reload the page."}


def update_job(body, actor="you", why=None):
    """Change a role as the cockpit or Claude asks. Every change to its stage, reason, note or folder goes in the log,
    with who asked (`you` or `claude`) and, from Claude, why."""
    with locked(JOBS) as store:
        j = store.get(body.get("id"))
        if not j:
            return {"error": "Gus can't find that role any more. Reload the page."}
        before, scored = changes.decisions(j), j.get("score") is not None
        out = edit_job(j, body)
        changes.append(changes.diff(body["id"], before, changes.decisions(j), actor, why), JOBS)
        cleared = scored and j.get("score") is None
    if cleared:
        service.score()  # now, not on the next scan: no board has to be read to score it
    return out


MOST_AGAIN = 60  # roles scored again in one go: four of the model's batches


def find_ad(jid):
    """Look for this role's employer ad now, for "Find employer's ad" on a role: its board, then a web search. A found ad
    gives the role its link, location and text, and it's scored again."""
    j = read(JOBS, {}).get(jid) if isinstance(jid, str) else None
    if not j:
        return {"error": "Gus can't find that role any more. Reload the page."}
    if j.get("ad_closed"):
        return {"error": "This ad has closed, so there's nothing to find"}
    ai = ai_state()
    if ai["paused"]:
        return {"error": {"off": "AI is off, so Gus can't search the web. Turn it on in Settings, AI",
                          "signed_out": "The Claude sign-in has expired, so Gus can't search the web. Sign in again in Settings, AI",
                          "limit": "Today's AI limit is used up, so the search waits until tomorrow"}.get(ai["paused"], "AI is paused, so Gus can't search the web")}
    return {"ok": True, "started": service.find_ad([jid])}


def score_again(ids):
    """Score these roles again as they stand, for you in the cockpit or Claude over MCP: after a change to your profile, or
    when a score looks wrong. No board is read. Each keeps the score it has until the new one arrives, so nothing is lost
    if scoring fails. A role scoring under 5 that's still new is skipped, as on any scan."""
    ids = list(dict.fromkeys(i for i in (ids if isinstance(ids, list) else []) if isinstance(i, str)))
    store = read(JOBS, {})
    if not ids or any(i not in store for i in ids):
        return {"error": "Gus can't find that role any more. Reload the page." if len(ids) < 2 else
                         "Gus can't find " + ", ".join(i for i in ids if i not in store)[:300]}
    if len(ids) > MOST_AGAIN:
        return {"error": f"That's {len(ids)} roles. Gus scores up to {MOST_AGAIN} again at a time"}
    if bare := [store[i] for i in ids if store[i].get("pruned")]:
        return {"error": f"{bare[0].get('title')} at {bare[0].get('company')} closed a while ago and its description was cleared, so there's nothing to score"}
    ai = ai_state()
    if ai["paused"]:
        return {"error": {"off": "AI is off, so nothing can be scored. Turn it on in Settings, AI",
                          "signed_out": "The Claude sign-in has expired, so nothing can be scored. Sign in again in Settings, AI",
                          "plan_limit": f"Claude's limit is reached, so nothing can be scored. Claude says: {(ai.get('plan_limit') or {}).get('says')}",
                          "limit": "Today's AI limit is used up, so scoring resumes tomorrow"}.get(ai["paused"], "AI is paused, so nothing can be scored")}
    service.score(ids)
    return {"ok": True, "roles": len(ids)}


def marks_left() -> dict:
    """What the marking screen shows: the roles still to mark, and how far through you are."""
    s = evals.state()
    return {"roles": evals.waiting(), "asked": s["asked"], "own": s["own"]}


def recent_changes(days=7, most=2000):
    """The last week of the change log, newest first, each change with its role's company and title."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    found = changes.find(since, jobs=JOBS)
    undo = changes.Undo(changes.all_changes(JOBS))
    shown = [c | ({"can_undo": True} if undo.can(c) else {}) | ({"undone_at": undo.undone[c["id"]]} if c.get("id") in undo.undone else {})
             for c in changes.named(found[:most], read(JOBS, {}))]
    wanted = {c.get("run") for c in shown} - {None}
    return {"changes": shown, "total": len(found), "runs": {r["id"]: r for r in runs.all_runs() if r["id"] in wanted},
            "seen": read(SEEN, {}).get("at")}


SEEN = DATA / "activity_seen.json"  # when you last opened What changed, so it can say what's new since


def looked():
    SEEN.write_text(json.dumps({"at": now()}))
    return {"ok": True}


def undo(body):
    """Take back changes Gus or Claude made, one line each: put the field back as it was, as your own change. Undoing an
    addition takes the thing away for good: a company is removed and never added again, news is dismissed, a person is closed."""
    ids = [i for i in (body.get("ids") if isinstance(body.get("ids"), list) else [body.get("id")]) if isinstance(i, str)][:200]
    log = changes.all_changes(JOBS)
    state, by_id = changes.Undo(log), {c.get("id"): c for c in log}
    done, said = 0, None
    for cid in ids:
        c = by_id.get(cid)
        if not c or not state.can(c):
            said = said or "That can't be undone any more: something has changed it since. Reload the page."
            continue
        reason = f"Undid what {'Claude' if c['actor'] == 'claude' else 'Gus'} did"
        with changes.undoing(cid, reason):
            with changes.watching("you"):
                problem = put_back(c, reason)
            if problem:
                said = said or problem
                continue
            if not any(o.get("undoes") == cid for o in changes.find(c.get("at"), jobs=JOBS)):  # it was already as before: still mark it taken back
                what = {"role": c["role"]} if c.get("role") else {"object": c["object"], "key": c["key"]}
                changes.append([{"id": f"chg_{now().replace('-', '').replace(':', '')[:15]}_{os.urandom(2).hex()}", "at": now(), **what,
                                 "field": c["field"], "old": c.get("new"), "new": c.get("old"), "actor": "you"}], JOBS)
        done += 1
    return {"ok": True, "undone": done} | ({"error": said} if said and not done else {"note": said} if said else {})


def put_back(c, reason):
    """Set what this line changed back to how it was. Returns what's wrong, or None."""
    obj, key, field, old = c.get("object") or "role", c.get("role") or c.get("key"), c.get("field"), c.get("old")
    if obj == "role":
        body = {"id": key, field: old if old is not None else ("new" if field == "stage" else "")}
        return update_job(body, "you", reason).get("error")
    if obj == "company":
        if key not in read(COMPANIES, {}):
            return "Gus can't find that company any more. Reload the page."
        if field == "added":
            veto(key)
        elif field in ("tier", "favourite") and (old in ("A", "B", "C") or field == "favourite"):
            return update_account({"name": key, field: old if field == "tier" else bool(old)}).get("error")
        else:  # a status, or a tier Gus had worked out and not set
            with locked(COMPANIES) as companies:
                if field == "tier":
                    companies[key].pop("tier", None)
                    companies[key].pop("tier_locked", None)
                elif old:
                    companies[key]["status"] = old
        return None
    if obj == "event":
        change = {"dismissed": True} if field == "added" else {"dismissed": bool(old)} if field == "dismissed" else {field: old or ""}
        return update_event({"id": key} | change).get("error")
    change = {"stage": "closed"} if field == "added" else {"stage": old or "mapped"} if field == "stage" else {"note": old or ""}
    return update_person({"id": key} | change).get("error")


def run_steps(run_id):
    """A run's steps, while they're kept, and its report."""
    rec = next((r for r in runs.all_runs() if r["id"] == run_id), None)
    if not rec:
        return {"error": "No such run"}
    return {"run": rec, "steps": runs.steps(run_id), "report": runs.report(rec), "kept_days": runs.KEEP_DAYS}


def point_at(j, url):
    """Send a role found away from the employer's board to the page you'd rather open, usually the employer's own. The link
    it had stays in `source_url`, as when radar.links finds the employer's ad, and a link that isn't a job site's shows as
    the company's, so nothing searches for another. No scan rewrites a link. Returns what's wrong, or None."""
    url = str(url or "").strip()
    if not re.match(r"https?://\S+$", url):
        return "The link needs to start with http"
    if url != j.get("url"):
        if j.get("url"):
            j.setdefault("source_url", j["url"])
        j["url"] = url
    if links.JOB_SITES.search(urlparse(url).hostname or ""):
        j.pop("link_kind", None)
    else:
        j["link_kind"] = "company"
    return None


def edit_job(j, body):
    """What update_job does to the role itself, with its checks. Saved by update_job, refusals included."""
    reason = body.get("skip_reason") or None
    if reason and reason not in SKIP_REASONS:
        return {"error": f"No such reason: {reason}. The reasons are {', '.join(SKIP_REASONS)}"}
    if reason and (body.get("stage") if body.get("stage") in JOB_STAGES else j.get("stage")) != "skipped":
        return {"error": "Only a role you skipped can have a reason for skipping it"}
    by_hand = j.get("source") == "manual"
    if any(k in body for k in (*DETAILS, "url", "description")):
        # What the ad says is yours to correct on a role you added, or one found second-hand (a job site, the web, email),
        # where the copy can be wrong. No scan rewrites these. A role read from the employer's board is their ad as written.
        if j.get("source") in (None, "board"):
            return {"error": "This role is read from the company's own board, so it follows the company's ad and can't be edited"}
        edits = {k: " ".join(str(body[k] or "").split())[:n] for k, n in DETAILS.items() if k in body}
        if "title" in edits and not edits["title"]:
            return {"error": "Needs a title"}
        if "url" in body and not by_hand:  # where its link goes: the link it had is kept
            if not re.match(r"https?://\S+$", str(body["url"] or "").strip()):
                return {"error": "The link needs to start with http"}
            point_at(j, body["url"])
        elif "url" in body:
            edits["url"] = str(body["url"] or "").strip()
            if edits["url"] and not re.match(r"https?://\S+$", edits["url"]):
                return {"error": "The link needs to start with http"}
        if "description" in body:
            edits["description"] = str(body["description"] or "").strip()[:MAX_DESCRIPTION]
            if edits["description"] != (j.get("description") or ""):
                j.pop("pruned", None)
        if edits.get("location") and edits["location"] != (j.get("location") or ""):
            j["location_from"] = "you"  # you said where it is: no longer a job site's guess
        if any(k in edits and edits[k] != (j.get(k) or "") for k in ("title", "location", "description")):
            edits.update(score=None, why=None, flags=[])  # scored on the old words: update_job has it scored again straight away
            j.pop("score_before_salary", None)
        j.update(edits)
    if body.get("stage") in JOB_STAGES and body["stage"] != j.get("stage"):
        j.setdefault("history", []).append({"stage": body["stage"], "at": now()})
        j["stage"] = body["stage"]
        j.pop("ad_back", None)  # you've seen that its ad is back and decided
        if j["stage"] != "skipped":
            j.pop("skip_reason", None)  # restored or taken up: the reason went with the skip
    if "skip_reason" in body:
        if reason:
            j["skip_reason"] = reason
        else:
            j.pop("skip_reason", None)
    if "note" in body:
        j["note"] = str(body["note"])[:2000]
    if "folder" in body:
        folder, problem = clean_folder(body["folder"])
        if problem:
            return {"error": problem}
        j["folder"] = folder
    return {"ok": True, "job": {k: v for k, v in j.items() if k != "description"}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def host_ok(self):
        """Refuse DNS rebinding: a website can point its own name at this machine, but the Host header gives it away."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in allowed_hosts()

    def authed(self):
        token = secret("cockpit_token")
        if not token:
            return True
        q = parse_qs(urlparse(self.path).query).get("t", [""])[0]
        c = SimpleCookie(self.headers.get("Cookie", "")).get("radar")
        self.token_in_url = bool(q) and hmac.compare_digest(q.encode(), token.encode())
        return self.token_in_url or (c is not None and hmac.compare_digest(c.value.encode(), token.encode()))

    def gzip_ok(self):
        return self.command == "GET" and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def send(self, code, body, ctype="application/json", zipped=None, tag=None):
        """zipped is the body already gzipped, when the caller keeps one; tag names this exact answer (an ETag)."""
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        text = not ctype.startswith("image/png")  # a PNG is compressed already
        packed = text and self.gzip_ok() and len(data) >= COMPRESS_FROM
        if packed:
            data = zipped or gzip.compress(data, 6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if packed:
            self.send_header("Content-Encoding", "gzip")
        if text:
            self.send_header("Vary", "Accept-Encoding")
        if tag:
            self.send_header("ETag", tag)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        if getattr(self, "token_in_url", False):  # only ever after the token has been verified
            self.send_header("Set-Cookie", f"radar={secret('cockpit_token')}; HttpOnly; SameSite=Strict; Max-Age=31536000; Path=/")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, b"Unknown host. Add it under Settings, Notifications, Cockpit address.", "text/plain")
        path = urlparse(self.path).path
        if path in STATIC:  # a fixed list, and nothing private: browsers fetch these before you've signed in
            name, ctype = STATIC[path]
            return self.send(200, (ROOT / "radar" / "static" / name).read_bytes(), ctype)
        if path == "/manifest.webmanifest":
            return self.send(200, MANIFEST, "application/manifest+json")
        if path == "/mcp":
            return self.send(405, {"error": "Claude connects here with POST. See Settings, Claude."})
        if not self.authed():
            return self.send(401, b"Add ?t=<your cockpit token> to the URL.", "text/plain")
        if path == "/":
            return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            body, zipped, tag = state_answer()
            if tag in (self.headers.get("If-None-Match") or ""):  # the page has this answer already
                return self.send(304, b"", tag=tag)
            return self.send(200, body, zipped=zipped, tag=tag)
        if path == "/api/job":
            return self.send(200, get_job(parse_qs(urlparse(self.path).query).get("id", [""])[0]))
        if path == "/api/settings":
            return self.send(200, settings_payload())
        if path == "/api/run-steps":
            return self.send(200, run_steps(parse_qs(urlparse(self.path).query).get("id", [""])[0]))
        if path == "/api/changes":  # Activity's What changed: the last week, asked for when Activity opens, not in /api/state
            return self.send(200, recent_changes())
        if path == "/api/marks":  # the roles still to mark for the scoring check, with their ads and without their scores
            return self.send(200, marks_left())
        if path == "/api/profile":
            return self.send(200, {"text": PROFILE.read_text() if PROFILE.exists() else ""})
        if path == "/api/run":
            return self.send(200, service.status())
        if path == "/api/first-run":
            return self.send(200, firstrun.status())
        self.send(404, {"error": "Not found"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= MAX_BODY:
            return self.send(413, {"error": "Too large"})
        raw = self.rfile.read(n)  # before any refusal: closing on unread data resets the connection, and the caller never learns why
        if not self.host_ok():
            return self.send(403, {"error": "Unknown host"})
        path = urlparse(self.path).path
        who = None
        if path == "/mcp":  # Claude, not the cockpit: its own token, and the cockpit's token doesn't open it
            from radar import mcp
            ok, who = mcp.allowed(self.headers)
            if not ok:
                return self.send(401, {"error": who})
        elif not self.authed():
            return self.send(401, {"error": "Not signed in"})
        if self.headers.get("Origin") and urlparse(self.headers["Origin"]).netloc != self.headers.get("Host"):
            return self.send(403, {"error": "Cross-site request refused"})
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return self.send(415, {"error": "Send JSON"})  # plain forms from other sites can't set this
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"error": "Bad JSON"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "Bad JSON"})
        if path == "/mcp":
            reply = mcp.handle(body, who, self.headers)
            return self.send(202, b"") if reply is None else self.send(mcp.http_status(reply), reply)
        if path == "/api/mcp-token":  # made here and shown once; Gus keeps only its hash
            from radar import mcp
            if body.get("action") == "remove":
                mcp.remove_token()
                return self.send(200, {"ok": True, "claude": mcp.status()})
            token = mcp.new_token(self.headers.get("Tailscale-User-Login") or "")
            return self.send(200, {"ok": True, "token": token, "claude": mcp.status()})
        if path in LOGGED:  # what this does to your companies, news and people goes in the change log as yours
            with changes.watching("you"):
                return self.post(path, body)
        return self.post(path, body)

    def post(self, path, body):
        if path == "/api/job":
            return self.send(200, update_job(body))
        if path == "/api/jobs/finish-closed":
            return self.send(200, finish_closed(body))
        if path == "/api/job/score":
            return self.send(200, score_again(body.get("ids")))
        if path == "/api/job/find-ad":
            return self.send(200, find_ad(body.get("id")))
        if path == "/api/job/add":
            return self.send(200, add_job(body))
        if path == "/api/undo":
            return self.send(200, undo(body))
        if path == "/api/marks":
            try:
                evals.mark(body.get("id"), body.get("mark"))
            except ValueError as e:
                return self.send(200, {"error": str(e)})
            return self.send(200, {"ok": True, **marks_left()})
        if path == "/api/changes/seen":
            return self.send(200, looked())
        if path == "/api/watch":
            job = read(JOBS, {}).get(body.get("id"))
            return self.send(200, {"ok": bool(job) and links.watch(job)})
        if path == "/api/role-contact":
            return self.send(200, role_contact(body))
        if path == "/api/interview":
            return self.send(200, interviews.act(body))
        if path == "/api/company/veto":
            if body.get("name") not in read(COMPANIES, {}):
                return self.send(200, {"error": "Gus can't find that company any more. Reload the page."})
            veto(str(body["name"]))
            return self.send(200, {"ok": True})
        if path == "/api/company/board":
            from radar.companies import accept_board, reject_board
            if body.get("name") not in read(COMPANIES, {}):
                return self.send(200, {"error": "Gus can't find that company any more. Reload the page."})
            return self.send(200, {"ok": (accept_board if body.get("accept") else reject_board)(str(body["name"]))})
        try:
            if path == "/api/settings":
                settings.save(body.get("changes") or {})
                return self.send(200, settings_payload())
            if path == "/api/secret":
                settings.set_secret(str(body.get("key")), str(body.get("value") or ""))
                return self.send(200, {"ok": True, "secrets": settings.secrets_masked()})
            if path == "/api/profile":
                PROFILE.parent.mkdir(exist_ok=True)
                PROFILE.write_text(str(body.get("text", "")))
                return self.send(200, {"ok": True})
            if path == "/api/move":
                return self.send(200, update_move(body))
            if path == "/api/person":
                return self.send(200, update_person(body))
            if path == "/api/event":
                return self.send(200, update_event(body))
            if path == "/api/company/add":
                return self.send(200, add_company(body))
            if path == "/api/account":
                return self.send(200, update_account(body))
            if path == "/api/company/find-board":
                return self.send(200, find_board(body))
            if path == "/api/company/no-board":
                return self.send(200, set_no_board(body))
            if path == "/api/network/import":
                from radar import network
                n = network.import_text(str(body.get("text", "")))
                hits = network.match()
                return self.send(200, {"ok": True, "connections": n, "matches": hits, "summary": network.summary()})
            if path == "/api/feeds/add":
                from radar.feeds import add_feed
                title, url = add_feed(str(body.get("text", "")), str(body.get("kind") or "newsletter"))
                return self.send(200, {"ok": True, "title": title, "url": url, **settings_payload()})
            if path == "/api/feeds/remove":
                from radar.feeds import remove_feed
                remove_feed(str(body.get("name", "")))
                return self.send(200, settings_payload())
            if path == "/api/first-run":
                return self.send(200, firstrun.update(body))
            if path == "/api/first-run/connect":
                return self.send(200, firstrun.connect(str(body.get("key") or "")))
            if path == "/api/ai-login":
                from radar import ai
                if settings.load().get("ai_provider", "claude_subscription") != "claude_subscription" and firstrun.set_up():
                    return self.send(200, {"error": "This install doesn't use a Claude login."})
                return self.send(200, ai.login_finish(str(body["code"])) if "code" in body else ai.login_start())
            if path == "/api/first-run/skip":
                return self.send(200, firstrun.skip())
            if path == "/api/first-run/hide":
                return self.send(200, firstrun.hide_get_started())
            if path == "/api/test-gmail":
                from radar import inbox
                return self.send(200, inbox.test())
            if path == "/api/test-ai":
                from radar import ai
                return self.send(200, ai.test())
            if path == "/api/run":
                job = body.get("job")
                if job not in ("run", "scan", "sources", "check"):
                    return self.send(400, {"error": "Unknown job"})
                return self.send(200, {"ok": True, "started": service.start(job)})
        except ValueError as e:
            return self.send(200, {"error": str(e)})
        self.send(404, {"error": "Not found"})


def main():
    host = sys.argv[sys.argv.index("--host") + 1] if "--host" in sys.argv else "127.0.0.1"
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8484
    if host not in ("127.0.0.1", "localhost", "::1") and not secret("cockpit_token"):
        sys.exit("Refusing to listen on the network without a cockpit token. Set one in Settings, Keys, first.")
    if host not in ("0.0.0.0", "::"):
        CLI_HOSTS.add(host.lower())
    print(f"Gus cockpit on http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
