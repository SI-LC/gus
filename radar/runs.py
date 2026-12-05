"""The record of each piece of work Gus does: data/runs.jsonl, one finished run per line, newest last, never edited.

A run is one job from the queue (Check roles, the Full run, scoring and the rest) or one research run (discover,
watchlist, moves, inbox). Each gets an id, which goes on every change it logs (`run` in data/changes.jsonl), so a change
leads back to its run and a run to its changes. A research run started by the Full run is that run's child.

The steps a run took are kept beside the reports, in data/runs/<id>.steps.jsonl, for KEEP_DAYS. After that only the
record here and the report remain. See docs/objects.md.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlparse

from radar import paths

ENV = "GUS_RUN"  # the run under way, handed to the commands it starts, so their change lines carry its id
KEEP_DAYS = 30
RESEARCH = ("discover", "watchlist", "moves", "inbox")
SHORT = 140


def log():
    return paths.DATA / "runs.jsonl"


def steps_file(run_id: str):
    return paths.DATA / "runs" / f"{run_id}.steps.jsonl"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current() -> str | None:
    return os.environ.get(ENV) or None


def valid(run_id) -> bool:
    return isinstance(run_id, str) and run_id.startswith("run_") and run_id.replace("_", "").isalnum()


def said(tool: str, given: dict) -> tuple[str, str]:
    """What a research run's tool call did, in plain words, and what it did it to. Nothing here is shown as a program would say it."""
    g = given if isinstance(given, dict) else {}
    if tool == "WebSearch":
        return "Searched the web", str(g.get("query") or "")
    if tool == "WebFetch":
        u = urlparse(str(g.get("url") or ""))
        return "Read a page", (u.netloc + u.path).rstrip("/")
    if tool == "Bash":
        cmd = " ".join(str(g.get("command") or "").split())
        if cmd.startswith("python3 -m radar."):
            return "Ran a Gus command", cmd[len("python3 -m radar."):]
        return "Ran a command", cmd
    path = str(g.get("file_path") or g.get("path") or "")
    try:
        path = os.path.relpath(path, paths.ROOT) if os.path.isabs(path) else path
    except ValueError:
        pass
    if tool == "Read":
        return "Read a file", path
    if tool in ("Edit", "Write"):
        return "Changed a data file", path
    if tool in ("Glob", "Grep"):
        return "Looked through its files", str(g.get("pattern") or "")
    return "Used a helper" if tool in ("Task", "Agent") else f"Used {tool}", ""


class Run:
    """The run under way: say each step as it happens, then how it ended."""

    def __init__(self, run_id: str, kind: str, name: str | None, parent: str | None):
        self.id, self.kind, self.name, self.parent = run_id, kind, name, parent
        self.at, self.count, self.ok, self.summary, self.report = now(), 0, None, "", None

    def step(self, what: str, detail: str | None = None, status: str | None = None, at: str | None = None) -> None:
        """One step, written as it happens so a run that dies still leaves what it did. Never breaks the run."""
        try:
            line = {"at": at or now(), "what": str(what)[:SHORT]}
            if detail:
                line["detail"] = " ".join(str(detail).split())[:SHORT]
            if status:
                line["status"] = status
            path = steps_file(self.id)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
            self.count += 1
        except Exception:
            pass

    def tool(self, name: str, given: dict) -> None:
        self.step(*said(name, given))

    def done(self, ok: bool, summary: str = "") -> None:
        self.ok, self.summary = bool(ok), str(summary or "")[:300]


@contextmanager
def record(kind: str, name: str | None = None):
    """Give this piece of work an id and keep its record. A run started inside another is its child. Work that raises is
    recorded as failed, with what it said, and the error carries on. Recording never breaks the work."""
    parent = current()
    run = Run(f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{secrets.token_hex(2)}", kind, name, parent)
    os.environ[ENV] = run.id
    try:
        yield run
    except BaseException as e:
        run.ok, run.summary = False, str(e)[:300]
        raise
    finally:
        if parent:
            os.environ[ENV] = parent
        else:
            os.environ.pop(ENV, None)
        try:
            _keep(run)
            forget()
        except Exception:
            pass


def _keep(run: Run) -> None:
    from radar import changes
    mine = {run.id} | {r["id"] for r in all_runs() if r.get("parent") == run.id}
    rec = {"id": run.id, "kind": run.kind, "at": run.at, "ended": now(), "ok": bool(run.ok) if run.ok is not None else True,
           "steps": run.count, "changes": sum(c.get("run") in mine for c in changes.all_changes(changes.JOBS) if (c.get("at") or "") >= run.at)}
    for k, v in (("name", run.name), ("summary", run.summary), ("parent", run.parent), ("report", run.report)):
        if v:
            rec[k] = v
    path = log()
    path.parent.mkdir(exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def all_runs() -> list[dict]:
    """Every finished run, oldest first. A line that isn't whole is left out."""
    try:
        lines = log().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("id"):
            out.append(r)
    return out


def steps(run_id: str) -> list[dict] | None:
    """The steps of a run, oldest first, or None once they're no longer kept."""
    if not valid(run_id):
        return None
    try:
        lines = steps_file(run_id).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def report(run: dict) -> str | None:
    """What a research run said when it finished, if it left a report."""
    name = run.get("report") or ""
    if not name or "/" in name or "\\" in name or not name.endswith(".md"):
        return None
    try:
        return (paths.DATA / "runs" / name).read_text(encoding="utf-8")
    except OSError:
        return None


def forget(days: int = KEEP_DAYS) -> int:
    """Remove the steps of runs older than this. Their records and reports stay."""
    gone, cutoff = 0, time.time() - days * 86400
    for p in (paths.DATA / "runs").glob("run_*.steps.jsonl"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                gone += 1
        except OSError:
            pass
    return gone


def last_research() -> dict | None:
    """The newest research run on record: when it ended, its steps and its changes."""
    found = [r for r in all_runs() if r.get("kind") in RESEARCH]
    return {k: found[-1].get(k) for k in ("id", "at", "ended", "steps", "changes", "ok")} if found else None
