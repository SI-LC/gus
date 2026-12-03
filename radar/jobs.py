"""One role, however many places list it.

Every source mints its own id (`gh:acme:123`, `adzuna:456`, `email:<id>:1`), so the same ad found twice would be two
records. `find_match` is the one check every writer makes before adding a role; `absorb` records the second sighting
on the record Gus already has. `dedupe` merges what slipped through before.

    python3 -m radar.jobs dedupe            # show the duplicates, change nothing
    python3 -m radar.jobs dedupe --apply    # merge them
    python3 -m radar.jobs settle            # job site roles since found on the employer's board become board roles (each scan does this too)
    python3 -m radar.jobs add '{"company": "Acme", "title": "Product Manager", "location": "London", "url": "https://acme.example/jobs/1"}'
                                            # how an agent adds a role it found on the web: checked, never written by hand
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from radar.matching import load_config, matches
from radar.paths import JOBS
from radar.schema import SKIP_REASON_WAS
from radar.store import locked, read

STAGE_ORDER = ["new", "skipped", "closed", "shortlisted", "preparing", "applied", "interviewing"]
TRACKING = re.compile(r"^(utm_|gh_src$|src$|ref$|source$|lever-source|ashby_jid$|fbclid$|gclid$)")


def same_company(s) -> str:
    s = re.sub(r"[(),.'’]", " ", (s or "").lower().replace("&", "and"))
    s = re.sub(r"\b(limited|ltd|plc|inc|llc|llp|sarl|gmbh|group|holdings?|uk|europe|emea|careers|company|the|corp|corporation)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def same_title(s) -> str:
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", (s or "").lower())
    s = re.sub(r"\bjob in .*$|\s[-–—|]\s*(london|uk|remote|hybrid|united kingdom).*$", " ", s)
    s = re.sub(r"\bsr\b\.?", "senior", s)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()


def same_url(url) -> str:
    """The address without tracking tags, a trailing slash or a fragment. Query keys that pick the job stay."""
    try:
        p = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    if not p.netloc:
        return ""
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING.match(k.lower())])
    # capitals in the path never pick a different job, and job sites copy them differently: /Omnea/ and /omnea/ are one board
    return urlunsplit(("https", p.netloc.lower().removeprefix("www."), p.path.rstrip("/").lower(), query, ""))


def board_of(jid: str) -> str:
    """`gh:acme` for `gh:acme:123`: the two ids on one board are two roles, whatever their titles."""
    return ":".join(str(jid).split(":")[:2])


ONE_EMPLOYER = {"google deepmind": "google", "deepmind": "google"}  # a job site says Google, Google's own board says DeepMind


def role_key(j: dict) -> tuple:
    company = same_company(j.get("company"))
    return ONE_EMPLOYER.get(company, company), same_title(j.get("title"))


REF_IN_AD = re.compile(r"\b(?:ref(?:erence)?|req(?:uisition)?)\b\.?(?:\s*(?:number|no|id|code)\b\.?)?\s*[:#]\s*(?=[\w/-]*\d)([A-Za-z0-9][\w/-]{2,19})", re.I)


def ref_of(j: dict) -> str:
    """The employer's own number for the vacancy: the one its board gives, or one the advert shows ("Job ref: R100"). Only a
    labelled number counts, as an advert is full of other numbers."""
    ref = j.get("ref") or ((m := REF_IN_AD.search(str(j.get("description") or ""))) and m[1]) or ""
    return str(ref).strip().upper()


def same_vacancy(a: dict, b: dict) -> bool:
    """The employer's own number for the vacancy is on both: an ad taken down and put up again gets a new id and keeps it."""
    return bool(ref_of(a)) and ref_of(a) == ref_of(b)


def numbered_apart(a: dict, b: dict) -> bool:
    """Both carry the employer's number and the numbers differ: the employer says they're two vacancies."""
    return bool(ref_of(a) and ref_of(b)) and ref_of(a) != ref_of(b)


AD_WORDS, AD_RUN, AD_ALIKE = 80, 5, 0.9  # shorter text is too alike to compare; adverts are compared by their runs of five words


@lru_cache(maxsize=4096)
def ad_runs(text: str) -> frozenset:
    """Every run of five words in an advert, or nothing when it's too short to tell one advert from another."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return frozenset(zip(*(words[i:] for i in range(AD_RUN)))) if len(words) >= AD_WORDS else frozenset()


def same_text(a: dict, b: dict) -> bool:
    """Nine in ten of the two adverts' runs of words are shared: one advert, perhaps lightly edited. Two roles that share
    only the company's opening and closing paragraphs are far short of this."""
    x, y = (ad_runs(str(j.get("description") or "")) for j in (a, b))
    return bool(x and y) and len(x & y) >= AD_ALIKE * len(x | y)


def mark_same_adverts(store: dict) -> None:
    """Sets `same_advert` on every role whose advert reads the same as another's at the company, in the same place, among
    roles whose ad is still open: the ids of those others. It may be one vacancy listed twice, or one advert reused for
    different roles, which only you can tell, so the roles are never merged for it."""
    by_company = {}
    for jid, j in store.items():
        j.pop("same_advert", None)
        if still_open(j) and (company := role_key(j)[0]) and ad_runs(str(j.get("description") or "")):
            by_company.setdefault(company, []).append(jid)
    for ids in by_company.values():
        for n, a in enumerate(ids):
            for b in ids[n + 1:]:
                if same_place(store[a], store[b]) and not numbered_apart(store[a], store[b]) and same_text(store[a], store[b]):
                    store[a].setdefault("same_advert", []).append(b)
                    store[b].setdefault("same_advert", []).append(a)


def same_ad(a: dict, b: dict, a_id: str, b_id: str) -> bool:
    """One vacancy whatever the two titles say: the employer's number is on both, from two different boards (on one board a
    number can cover several ads), in the same place. Never by the advert's wording: employers reuse one advert for
    different roles and change only the title."""
    return same_vacancy(a, b) and board_of(a_id) != board_of(b_id) and same_place(a, b)


PURSUING = ("shortlisted", "preparing", "applied", "interviewing")  # you've chosen it and haven't finished with it


def same_place(a: dict, b: dict) -> bool:
    """Both ads name the same place, or one names none. The same title in another city is another opening."""
    x, y = (re.sub(r"[^a-z0-9]+", " ", str(j.get("location") or "").lower()).strip() for j in (a, b))
    return not x or not y or x == y


def is_live(j: dict) -> bool:
    return not j.get("ad_closed") and j.get("stage") not in ("closed", "skipped")


def still_open(j: dict) -> bool:
    """Its ad is still up, whatever you did with it. A role you skipped is still that role when another site lists it, so it
    mustn't come back as new; one whose ad has closed can't be the ad just found."""
    return not j.get("ad_closed") and j.get("stage") != "closed"


def aliases(store: dict) -> dict:
    """Every id a stored role has been seen under, including its own."""
    out = {}
    for jid, j in store.items():
        out[jid] = jid
        for aid in j.get("also") or {}:
            out.setdefault(aid, jid)
    return out


def find_match(store: dict, role: dict, alias: dict | None = None) -> str | None:
    """The id of the stored role this one is, or None. By id (or an id it was absorbed under), then by address, then within
    the company: first a role you're pursuing in the same place, which is that role advertised again unless the
    employer's own vacancy numbers say otherwise; then among roles whose ad is still open, the same title found somewhere
    other than this one's own board, or on it under the same vacancy number. Where the titles differ, the same vacancy
    number from another board, in the same place, is still that role (`same_ad`)."""
    alias = aliases(store) if alias is None else alias
    rid = role.get("id")
    if rid in alias:
        return alias[rid]
    url = same_url(role.get("url"))
    key = role_key(role)
    by_key = yours = None
    for jid, j in store.items():
        if url and (same_url(j.get("url")) == url or any(same_url(a.get("url")) == url for a in (j.get("also") or {}).values())):
            return jid
        if not key[0] or (yours is not None and by_key is not None):
            continue
        theirs = role_key(j)
        if theirs[0] != key[0]:
            continue
        titled = bool(key[1]) and theirs[1] == key[1]
        alike = same_ad(j, role, jid, rid)
        if yours is None and j.get("stage") in PURSUING and ((titled and same_place(j, role) and not numbered_apart(j, role)) or alike):
            yours = jid
        if by_key is None and still_open(j) and ((titled and (board_of(jid) != board_of(rid) or same_vacancy(j, role))) or alike):
            by_key = jid
    return yours or by_key


JOB_SITES = ("adzuna", "jsearch")  # sources that only ever give a job site's copy of an ad


def to_board(job: dict, url: str | None = None) -> bool:
    """A role a job site found, now found on the employer's own board, becomes a board role: the board's link, no job site
    label. `found_via` keeps the job site and `source_url` its link; the id stays, so nothing pointing at the role breaks."""
    if job.get("source") not in JOB_SITES:
        return False
    job["found_via"], job["source"], job["link_kind"] = job["source"], "board", "company"
    if url and url != job.get("url"):
        job.setdefault("source_url", job.get("url"))
        job["url"] = url
    return True


COUNTRY_ONLY = {"uk", "united kingdom", "gb", "great britain"}
NOT_CONFIRMED = "Location not confirmed"  # the place such a role is filed under in Role Inbox


def location_unconfirmed(job: dict) -> bool:
    """A job site's location that says nothing about where the role is: only the country, which is where a job site files an
    ad it can't place (most are abroad), or Adzuna's "New York, Lincoln", New York City filed under a Lincolnshire village.
    It stays so until the employer's own ad gives the location (`location_from`), or you correct it."""
    if (job.get("found_via") or job.get("source")) not in JOB_SITES or job.get("location_from"):
        return False
    parts = [p.strip().lower() for p in (job.get("location") or "").split(",") if p.strip()]
    return set(parts) <= COUNTRY_ONLY or parts[:2] == ["new york", "lincoln"]


def from_employer(job: dict, location: str | None = None, description: str | None = None) -> bool:
    """Take the location and the advert's text from the employer's own ad, which a job site gets wrong or cuts short. The job
    site's location is kept in `location_was`. Returns whether anything a score rests on changed."""
    changed = False
    location = re.sub(r"\s+", " ", location or "").strip()
    if location:
        if location != job.get("location"):
            if job.get("location"):
                job.setdefault("location_was", job["location"])
            job["location"], changed = location, True
        job["location_from"] = "employer"
    if description and len(description) > len(job.get("description") or ""):
        job["description"], job["text_kind"], changed = description, "posting", True
    return changed


def board_sighting(job: dict) -> str | None:
    """The link of this role on the employer's own board, if Gus has found it there."""
    if job.get("board") and job.get("link_kind") == "company":  # radar.links found it on the board and pointed the role there
        return job.get("url")
    return next((a.get("url") for a in (job.get("also") or {}).values() if a.get("source") == "board" and a.get("url")), None)


def settle_sources(store: dict) -> list[str]:
    """Roles a job site found and Gus has since found on the board, from before board sightings became board roles. Returns their ids."""
    return [jid for jid, j in store.items() if j.get("source") in JOB_SITES and (url := board_sighting(j)) and to_board(j, url)]


def rename_skip_reasons(store: dict) -> list[str]:
    """Roles skipped for a reason the list no longer has, given the one that replaced it. Returns their ids."""
    renamed = [jid for jid, j in store.items() if j.get("skip_reason") in SKIP_REASON_WAS]
    for jid in renamed:
        store[jid]["skip_reason"] = SKIP_REASON_WAS[store[jid]["skip_reason"]]
    return renamed


def absorb(existing: dict, role: dict, now: str) -> None:
    """A second sighting of a role Gus has: remembered on the record, which fills any gaps from it."""
    rid = role.get("id")
    if rid and rid != existing.get("id"):
        boards = {board_of(i) for i in (existing.get("id"), *(existing.get("also") or {})) if i}
        if existing.get("stage") in PURSUING and rid not in (existing.get("also") or {}) and (existing.get("ad_closed") or board_of(rid) in boards):
            existing["readvertised"] = now  # a new ad for the role you're pursuing, where its old one was or after that closed
        existing.setdefault("also", {})[rid] = {k: v for k, v in (("url", role.get("url")), ("source", role.get("source")), ("seen", now)) if v}
        if role.get("source") == "board":
            to_board(existing, role.get("url"))  # the employer's own ad: shown as theirs, at their link
    existing["last_seen"] = now
    for k in ("location", "posted", "salary_max", "ref"):
        if not existing.get(k) and role.get(k):
            existing[k] = role[k]
    if role.get("description") and (not existing.get("description") or
                                    (existing.get("text_kind") == "summary" and role.get("text_kind", "posting") == "posting")):
        existing["description"] = role["description"]  # the employer's own words score better than a job site's précis
        existing["text_kind"] = role.get("text_kind", "posting")


def ad_is_back(job: dict, now: str) -> None:
    """The ad for a role you closed went from its board and is listed again: the role returns to Role Inbox as new, saying
    so (`ad_back`), with its score, note, folder and history. Your next move of it clears the label."""
    job["stage"], job["ad_back"] = "new", now


def rank(j: dict) -> tuple:
    """Which copy to keep: the furthest along, then the scored one, then the earliest seen."""
    return (STAGE_ORDER.index(j.get("stage")) if j.get("stage") in STAGE_ORDER else 0, j.get("score") is not None,
            bool(j.get("history")), -len(str(j.get("first_seen") or "9")), str(j.get("first_seen") or "9"))


def groups(store: dict) -> list[list[str]]:
    """Ids that are one role: the same address, or the same company and title on different boards, or on one board under
    the same vacancy number, among live roles; or, whatever the titles, the same vacancy number from two boards in the same
    place (`same_ad`), among roles whose ad is still open."""
    parent = {jid: jid for jid in store}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[find(a)] = find(b)

    by_url, by_key, by_company = {}, {}, {}
    for jid, j in store.items():
        for u in [j.get("url")] + [a.get("url") for a in (j.get("also") or {}).values()]:
            u = same_url(u)
            if u:
                if u in by_url:
                    union(jid, by_url[u])
                by_url.setdefault(u, jid)
        key = role_key(j)
        if is_live(j) and key[0] and key[1]:
            by_key.setdefault(key, []).append(jid)
        if still_open(j) and key[0] and ref_of(j):
            by_company.setdefault(key[0], []).append(jid)
    for ids in by_key.values():
        boards = [board_of(i) for i in ids]
        if len(set(boards)) == len(boards):  # a title two live roles share on one board is two roles: too ambiguous to merge by title
            for other in ids[1:]:
                union(ids[0], other)
        reposted = {}
        for i in ids:
            if ref_of(store[i]):
                union(i, reposted.setdefault((board_of(i), ref_of(store[i])), i))
    for ids in by_company.values():
        for n, a in enumerate(ids):
            for b in ids[n + 1:]:
                if find(a) != find(b) and same_ad(store[a], store[b], a, b):
                    union(a, b)
    out = {}
    for jid in store:
        out.setdefault(find(jid), []).append(jid)
    return [g for g in out.values() if len(g) > 1]


def merge(store: dict, group: list[str], now: str) -> tuple[str, list[str]]:
    """Fold a group into its best copy. Returns the kept id and the ids that went."""
    keep = max(group, key=lambda jid: (rank(store[jid]), jid))
    gone = [jid for jid in group if jid != keep]
    for jid in gone:
        j = store.pop(jid)
        absorb(store[keep], {**j, "id": jid}, j.get("last_seen") or now)
        for aid, a in (j.get("also") or {}).items():
            store[keep].setdefault("also", {}).setdefault(aid, a)
        if (j.get("first_seen") or "9") < (store[keep].get("first_seen") or "9"):
            store[keep]["first_seen"] = j["first_seen"]
        for k in ("note", "folder", "why", "flags"):
            if not store[keep].get(k) and j.get(k):
                store[keep][k] = j[k]
        if j.get("score") is not None and store[keep].get("score") is None:
            store[keep]["score"], store[keep]["why"] = j["score"], j.get("why")
        for pid, when in (j.get("contacts") or {}).items():
            store[keep].setdefault("contacts", {}).setdefault(pid, when)
        store[keep]["history"] = sorted((store[keep].get("history") or []) + (j.get("history") or []), key=lambda h: h.get("at") or "")
        if not store[keep]["history"]:
            del store[keep]["history"]
    store[keep]["last_seen"] = max(filter(None, [store[keep].get("last_seen"), now]))
    return keep, gone


def repoint(events: dict, moves: dict, keep: str, gone: list[str]) -> None:
    """A merged copy's role event and any move on it follow the kept role."""
    kept_eid = f"role:{keep}"
    for jid in gone:
        eid = f"role:{jid}"
        if eid in events:
            if kept_eid not in events:
                events[kept_eid] = {**events.pop(eid), "job_id": keep, "source": f"job:{keep}"}
            else:
                del events[eid]
        for m in moves.values():
            if m.get("event_id") == eid:
                m["event_id"] = kept_eid


def dedupe(apply: bool = False) -> list[tuple[str, list[str]]]:
    from radar.accounts import MOVES
    from radar.events import EVENTS

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    done = []
    with locked(JOBS) as store:
        found = groups(store)
        if not apply:
            return [(max(g, key=lambda jid: (rank(store[jid]), jid)), sorted(g)) for g in found]
        with locked(EVENTS) as events, locked(MOVES) as moves:
            for g in found:
                keep, gone = merge(store, g, now)
                repoint(events, moves, keep, gone)
                done.append((keep, gone))
    return done


def web_id(role: dict) -> str:
    """The same ad found on the web twice gets the same id, so adding it again changes nothing."""
    slug = lambda s: re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")
    return f"web:{slug(same_company(role['company']))[:30]}:{slug(role['title'])[:40]}-{hashlib.sha256(same_url(role['url']).encode()).hexdigest()[:6]}"


def manual_id(company: str, title: str) -> str:
    """A role you add by hand has no ad to take an id from: the same company and title is the same role, so adding it twice changes nothing."""
    slug = re.sub(r"[^a-z0-9]+", "-", (same_company(company) or str(company).lower())).strip("-")[:30] or "company"
    return f"manual:{slug}:{hashlib.sha256(same_title(title).encode()).hexdigest()[:8]}"


def add(rows: list, source: str = "web") -> list[tuple[str, str]]:
    """Roles an agent found by reading the web, each put through the checks every other source gets. Returns (what happened,
    id or reason) per role: "added"; "have" when Gus has this ad already, from any source, and the sighting is recorded on
    it; "no" when it's malformed or outside the candidate's titles and locations. An agent never decides what is a duplicate."""

    cfg, now, out = load_config(), datetime.now(timezone.utc).isoformat(timespec="seconds"), []
    with locked(JOBS) as store:
        alias = aliases(store)
        for r in rows:
            if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r[k].strip() for k in ("company", "title", "url")):
                out.append(("no", "needs company, title and url"))
                continue
            if not r["url"].startswith("https://"):
                out.append(("no", "the url must be the ad's own https address"))
                continue
            role = {"id": web_id(r), "company": r["company"].strip(), "title": r["title"].strip(), "url": r["url"].strip(),
                    "location": str(r.get("location") or "").strip(), "posted": r.get("posted") or None,
                    "description": str(r.get("description") or "").strip()}
            if (have := find_match(store, role, alias)) is not None:
                if have != role["id"]:
                    absorb(store[have], {**role, "source": source}, now)
                    alias[role["id"]] = have
                store[have]["last_seen"] = now
                out.append(("have", have))
            elif not matches(role, cfg):
                out.append(("no", f"not one of the candidate's titles and locations: {role['title']} | {role['location'] or 'no place given'}"))
            else:
                store[role["id"]] = {**role, "first_seen": now, "last_seen": now, "stage": "new", "score": None, "why": None, "source": source}
                alias[role["id"]] = role["id"]
                out.append(("added", role["id"]))
    return out


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "add":
        try:
            rows = json.loads(sys.argv[2])
        except ValueError:
            sys.exit("add takes one JSON object, or a list of them")
        for what, detail in add(rows if isinstance(rows, list) else [rows]):
            print({"added": "added", "have": "already have it, as", "no": "not added:"}[what], detail)
        return
    if sys.argv[1:2] == ["settle"]:
        with locked(JOBS) as store:
            done = settle_sources(store)
        print(f"{len(done)} roles a job site found are now board roles" + (f": {', '.join(done)}" if done else ""))
        return
    if len(sys.argv) < 2 or sys.argv[1] != "dedupe":
        print(__doc__)
        return
    apply = "--apply" in sys.argv
    store = read(JOBS)
    for keep, group in dedupe(apply):
        j = store.get(keep) or {}
        others = [i for i in group if i != keep]
        print(f"{'merged' if apply else 'would merge'} {', '.join(others)} into {keep}  ({j.get('company')}: {str(j.get('title'))[:60]})")
    if not apply:
        print("Nothing changed. Run again with --apply to merge.", file=sys.stderr)


if __name__ == "__main__":
    main()
