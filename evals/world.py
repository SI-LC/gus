"""An install in a temporary folder: the repo's own files and nothing private, running for real. new=True is brand new:
no profile, settings or watchlist, as on the day someone installs it. Otherwise it's already set up for made-up searches.

Only two things are faked, both in evals/fake: job boards and the claude command. HOME is temporary too.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKE = ROOT / "evals" / "fake"
WATCHLIST = "company,ats,slug,sector\nHarborlight,greenhouse,harborlight,ai-lab\n"
STARTER = "company,ats,slug,sector\nHarborlight,greenhouse,harborlight,software\n"
PROFILE = "# Candidate profile\n\n## What I want\n- Made-up target roles\n"
# A company found with no careers address, whose board Gus guessed from its name: it waits for a person in Companies
COMPANIES = {"Lanternfield": {"status": "candidate", "added": "2026-11-01",
                              "board_guess": {"board": "greenhouse:lanternfield", "url": "https://job-boards.greenhouse.io/lanternfield",
                                              "open_roles": 3, "found": "2026-11-01"}},
             # Two you watch with no board: one whose careers page names its board, one with no board to find
             "Marrowgate": {"status": "watched", "added": "2026-11-01", "fit": 7, "product": "Made-up ledger for shipping firms."},
             "Pellwick": {"status": "watched", "added": "2026-11-01", "fit": 7, "product": "Made-up booking tool for small theatres."}}
SETTINGS = {"title_include": "product manager\nproduct owner", "location_include": "london\nremote (exactly)",
            "where_groups": "London: london\nRemote: remote, anywhere\nElsewhere: *",
            "role_kinds": "Forward deployed: forward deployed\nProduct: *"}
# A role a job site found first, which the scan then finds on Harborlight's own board
JOB_SITE_ROLE = {"adzuna:1002": {"id": "adzuna:1002", "company": "Harborlight", "title": "Product Manager, Growth", "location": "London",
                                 "url": "https://www.adzuna.co.uk/jobs/details/1002", "posted": "2026-01-01", "source": "adzuna",
                                 "text_kind": "summary", "description": "A made-up job site summary.", "stage": "new", "score": 6,
                                 "why": "Made-up reason for Product Manager, Growth.", "flags": [], "first_seen": "2026-01-01T09:00:00+00:00",
                                 "last_seen": "2026-01-01T09:00:00+00:00"}}
# A role you closed whose ad had gone from the board: the made-up board lists it again, so the next scan finds it back
CLOSED_ROLE_AD_BACK = {"gh:harborlight:1": {"id": "gh:harborlight:1", "company": "Harborlight", "title": "Senior Product Manager", "location": "London",
                                            "url": "https://example.com/roles/1", "posted": "2026-01-01", "source": "board",
                                            "description": "Own the Senior Product Manager roadmap at Harborlight.", "stage": "closed", "score": 8,
                                            "why": "Made-up reason for Senior Product Manager.", "flags": [], "note": "They paused hiring until the new year.",
                                            "history": [{"stage": "shortlisted", "at": "2026-01-02T09:00:00+00:00"}, {"stage": "closed", "at": "2026-01-20T09:00:00+00:00"}],
                                            "first_seen": "2026-01-01T09:00:00+00:00", "last_seen": "2026-01-18T09:00:00+00:00",
                                            "missed": 2, "ad_closed": "2026-01-20T08:00:00+00:00"}}
# Two roles you're pursuing whose ads went from the board a while ago: one not applied for yet, one at interview
ADS_CLOSED = {f"gh:harborlight:{n}": {"id": f"gh:harborlight:{n}", "company": "Harborlight", "title": title, "location": "London",
                                      "url": f"https://example.com/roles/{n}", "posted": "2026-01-01", "source": "board",
                                      "description": f"Own the {title} roadmap at Harborlight.", "stage": stage, "score": 8,
                                      "why": f"Made-up reason for {title}.", "flags": [], "history": [{"stage": stage, "at": "2026-01-02T09:00:00+00:00"}],
                                      "first_seen": "2026-01-01T09:00:00+00:00", "last_seen": "2026-01-18T09:00:00+00:00",
                                      "missed": 2, "ad_closed": "2026-01-20T08:00:00+00:00"}
              for n, title, stage in ((901, "Product Manager, Billing", "shortlisted"), (902, "Product Manager, Partnerships", "interviewing"))}
# A role only a job site has: its company has no board Gus reads, so its link stays the job site's
JOB_SITE_ONLY_ROLE = {"jsearch:2001": {"id": "jsearch:2001", "company": "Tidewater Labs", "title": "Product Manager, Platform", "location": "London",
                                       "url": "https://www.jobleads.com/gb/job/2001", "via": "JobLeads", "posted": "2026-01-01", "source": "jsearch",
                                       "text_kind": "summary", "description": "A made-up job site summary.", "stage": "new", "score": 6,
                                       "why": "Made-up reason for Product Manager, Platform.", "flags": [], "first_seen": "2026-01-01T09:00:00+00:00",
                                       "last_seen": "2026-01-01T09:00:00+00:00", "link_checked": "2026-01-01"}}
# A role a job site filed under the whole country: the employer's ad (fake/claude finds it) says it's in San Francisco
JOB_SITE_UK_ROLE = {"adzuna:3001": {"id": "adzuna:3001", "company": "Tidewater Labs", "title": "Product Manager, Platform", "location": "UK, UK",
                                    "url": "https://www.adzuna.co.uk/jobs/details/3001", "via": "Adzuna", "posted": "2026-01-01", "source": "adzuna",
                                    "description": "A made-up job site summary.", "stage": "new", "score": 6,
                                    "why": "Made-up reason for Product Manager, Platform.", "flags": [], "first_seen": "2026-01-01T09:00:00+00:00",
                                    "last_seen": "2026-01-01T09:00:00+00:00", "link_checked": "2026-01-01"}}
# A second company whose board has answered "slow down" since three days ago
REFUSING = "Quillmere,greenhouse,quillmere,software\n"


def refused_for_days(days=3) -> dict:
    then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return {"Quillmere": {"board": "greenhouse:quillmere", "read": then, "since": then, "failed": "HTTP Error 429: Too Many Requests"}}


BOOT = "from radar import service; service.main()"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class World:
    def __init__(self, new=False, signed_out=False, job_site=False, refusing=False, job_site_only=False, limit_reached=False, job_site_uk=False, ad_back=False, ads_closed=False):
        self.base = Path(tempfile.mkdtemp(prefix="gus-smoke-"))
        self.app, self.home = self.base / "app", self.base / "home"
        files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout.split("\n")
        for name in filter(None, files):
            if (ROOT / name).is_file():
                target = self.app / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, target)
        (self.app / "starter-boards.csv").write_text(STARTER)
        if not new:
            (self.app / "profile" / "profile.md").write_text(PROFILE)
            (self.app / "watchlist.csv").write_text(WATCHLIST)
            (self.app / "settings.json").write_text(json.dumps(SETTINGS))
            (self.app / "data").mkdir(exist_ok=True)
            (self.app / "data" / "companies.json").write_text(json.dumps(COMPANIES))
            if refusing:
                (self.app / "watchlist.csv").write_text(WATCHLIST + REFUSING)
                (self.app / "data" / "board_health.json").write_text(json.dumps(refused_for_days()))
                week_ago = str((datetime.now(timezone.utc) - timedelta(days=7)).date())  # when every board was still read
                (self.app / "data" / "board_history.json").write_text(json.dumps({week_ago: {"boards": 2, "unread": [], "no_board": 0, "no_board_watched": 0}}))
            if job_site:
                (self.app / "data" / "jobs.json").write_text(json.dumps(JOB_SITE_ROLE))
            if job_site_only:
                (self.app / "data" / "jobs.json").write_text(json.dumps(JOB_SITE_ONLY_ROLE))
            if job_site_uk:
                (self.app / "data" / "jobs.json").write_text(json.dumps(JOB_SITE_UK_ROLE))
            if ad_back:
                (self.app / "data" / "jobs.json").write_text(json.dumps(CLOSED_ROLE_AD_BACK))
            if ads_closed:
                (self.app / "data" / "jobs.json").write_text(json.dumps(ADS_CLOSED))
        tools = self.home / ".local" / "bin"
        tools.mkdir(parents=True)
        for tool in ("claude", "osascript"):
            shutil.copy2(FAKE / tool, tools / tool)
        kept = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # a Git hook sets these to the real repo
        self.env = {**kept, "HOME": str(self.home), "PYTHONPATH": str(FAKE), "PATH": f"{tools}:{os.environ['PATH']}"}
        for key in ("ANTHROPIC_API_KEY", "NTFY_TOPIC", "X_BEARER_TOKEN"):
            self.env.pop(key, None)
        if signed_out:
            (self.home / "signed-out").touch()
        if limit_reached:
            (self.home / "limit-reached").touch()
        self.server = None
        self.url = ""

    def scan(self):
        """The real scan script, as the daily run and the Check roles button run it."""
        return subprocess.run(["bash", "run.sh"], cwd=self.app, env=self.env, capture_output=True, text=True, timeout=180)

    def copy(self) -> World:
        """A second install in the state this one is in now, in its own folder, so one scan can start many checks."""
        twin = object.__new__(World)
        twin.base = Path(tempfile.mkdtemp(prefix="gus-smoke-"))
        twin.app, twin.home = twin.base / "app", twin.base / "home"
        shutil.copytree(self.app, twin.app, symlinks=True)
        shutil.copytree(self.home, twin.home, symlinks=True)
        twin.env = {**self.env, "HOME": str(twin.home), "PATH": self.env["PATH"].replace(str(self.home), str(twin.home), 1)}
        twin.server, twin.url = None, ""
        return twin

    def crashes(self) -> dict:
        """run.sh carries on past a failed step, so a crash only shows up in its logs."""
        return {p.name: p.read_text()[-600:] for p in (self.app / "data").glob("*.log") if "Traceback" in p.read_text()}

    def ai_calls(self) -> int:
        log = self.home / "claude-calls.log"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def start(self, port=None):
        port = port or free_port()
        self.url = f"http://127.0.0.1:{port}"
        self.server = subprocess.Popen(["python3", "-c", BOOT, "--port", str(port)], cwd=self.app, env=self.env,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for _ in range(100):
            if self.server.poll() is not None:
                raise RuntimeError(f"The cockpit stopped on start:\n{self.server.stdout.read()[-800:]}")
            try:
                urllib.request.urlopen(self.url, timeout=1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("The cockpit didn't start within 10 seconds")

    def stop(self):
        if self.server:
            self.server.terminate()
            self.server.wait(timeout=10)
            self.server.stdout.close()
            self.server = None

    def close(self):
        self.stop()
        shutil.rmtree(self.base, ignore_errors=True)

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=10) as r:
            return json.loads(r.read())

    def post(self, path, body, headers=None):
        request = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", **(headers or {})})
        with urllib.request.urlopen(request, timeout=10) as r:
            return json.loads(r.read())
