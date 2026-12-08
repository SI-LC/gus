"""Loaded by every Python process in a smoke test: one made-up job board, and no way to reach the real internet.
The demo (evals/demo.py) adds its own pages, in boards.json in the made-up home folder."""
import io
import json
import os
import socket
import urllib.error
import urllib.request

BOARD = "https://boards-api.greenhouse.io/v1/boards/harborlight/jobs"
QUIET = "https://boards-api.greenhouse.io/v1/boards/quillmere/jobs"  # a board that tells every visitor to slow down
HOME = "https://harborlight.com/"  # its own site, which links to its board: how Gus knows the site is really theirs
HOME_PAGE = '<html><head><title>Harborlight</title></head><body><a href="https://job-boards.greenhouse.io/harborlight">Careers</a></body></html>'
ROLES = [(1, "Senior Product Manager", "London"), (2, "Product Manager, Growth", "London"), (3, "Product Owner", "London"),
         (4, "Software Engineer", "London"), (5, "Product Manager", "San Francisco"), (6, "Growth Product Manager", "London")]
# roles 2 and 6 share one advert under two titles: Gus keeps both and each says so
GROWTH_AD = ("<p>Harborlight helps small ports plan their berths, and the growth team brings new harbour masters to it.</p>"
             + "<p>You will own sign-up, activation and the first week, run experiments with design and engineering, talk to "
               "harbour masters every week, decide what to measure and ship the changes that make new ports stay.</p>" * 3
             + "<p>We work from London three days a week and we welcome applications from every background.</p>")


def listing(n, title, place):
    return {"id": n, "title": title, "absolute_url": f"https://example.com/roles/{n}", "location": {"name": place},
            "first_published": "2026-01-01T09:00:00Z"}


try:
    with open(os.path.join(os.environ.get("HOME", ""), "boards.json")) as f:
        PAGES = json.load(f)
except OSError:
    PAGES = {}


def reply_for(url):
    if url in PAGES:
        return PAGES[url]
    if url == HOME:
        return HOME_PAGE
    if url == "https://tidewater.example/jobs/platform-pm":  # the employer's ad the made-up web search finds
        return "<h1>Product Manager, Platform</h1><p>San Francisco, CA</p>"
    if url == "https://marrowgate.example/careers":  # a careers page that names the company's board
        return '<html><body><a href="https://job-boards.greenhouse.io/marrowgate">Open roles</a></body></html>'
    if url == "https://boards-api.greenhouse.io/v1/boards/marrowgate/jobs":
        return {"jobs": [listing(1, "Product Manager, Ledger", "London")]}
    if url == BOARD:
        return {"jobs": [listing(*r) for r in ROLES]}
    for r in ROLES:
        if url == f"{BOARD}/{r[0]}":
            return {**listing(*r), "content": GROWTH_AD if r[0] in (2, 6) else f"<p>Own the {r[1]} roadmap at Harborlight.</p>", "offices": []}
    return None


class Response(io.BytesIO):
    headers = {}


def urlopen(request, *args, **kwargs):
    url = request if isinstance(request, str) else request.full_url
    if url == QUIET and url not in PAGES:
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
    body = reply_for(url)
    if body is None:  # a 404 fails straight away, where a dropped connection would be retried
        raise urllib.error.HTTPError(url, 404, "Not in the smoke test's world", {}, None)
    return Response(body.encode() if isinstance(body, str) else json.dumps(body).encode())


real_connect = socket.socket.connect


def connect(self, address):
    if self.family == socket.AF_INET and address[0] != "127.0.0.1":
        raise OSError(f"Smoke tests can't reach {address[0]}")
    if self.family == socket.AF_INET6:
        raise OSError("Smoke tests can't reach the internet")
    return real_connect(self, address)


urllib.request.urlopen = urlopen
socket.socket.connect = connect
