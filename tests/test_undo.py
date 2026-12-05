"""Taking back what Gus or Claude did (changes.Undo, server.undo): what can be undone, what undoing does, and the count of it."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from radar import accounts as A, changes, companies as C, events as E, server


def at(days_ago=0, n=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago) + timedelta(seconds=n)).isoformat(timespec="seconds")


def line(i, actor, field="stage", old="new", new="skipped", days_ago=0, **what):
    return {"id": f"chg_{i}", "at": at(days_ago, i), **(what or {"role": "a"}), "field": field, "old": old, "new": new, "actor": actor}


class WhatCanBeUndone(unittest.TestCase):
    def can(self, log):
        u = changes.Undo(log)
        return [c["id"] for c in log if u.can(c)]

    def test_only_what_gus_or_claude_did_and_never_your_own(self):
        log = [line(1, "you", role="a"), line(2, "triage", role="b"), line(3, "claude", role="c"), line(4, "research", object="company", key="Acme", field="added", old=None, new="candidate"),
               line(5, "scan", role="d")]
        self.assertEqual(self.can(log), ["chg_2", "chg_3", "chg_4", "chg_5"])

    def test_not_once_something_later_changed_the_same_field_or_the_thing_is_gone(self):
        log = [line(1, "triage", role="a"), line(2, "you", role="a", old="skipped", new="new"),  # you moved it since
               line(3, "claude", role="b", field="note", old="", new="x"), line(4, "you", role="b"),  # another field: the note can still go back
               line(5, "research", object="company", key="Acme", field="tier", old="B", new="A"), line(6, "you", object="company", key="Acme", field="removed", old=None, new=True)]
        self.assertEqual(self.can(log), ["chg_3"])

    def test_not_after_30_days_and_not_a_deletion(self):
        log = [line(1, "triage", role="a", days_ago=31), line(2, "triage", role="b", days_ago=29),
               line(3, "research", object="event", key="e1", field="deleted", old="Series B", new=None)]
        self.assertEqual(self.can(log), ["chg_2"])

    def test_not_twice_and_your_taking_back_is_not_a_later_change_that_blocks_another(self):
        log = [line(1, "claude", role="a", field="note", old="", new="first"), line(2, "you", role="a", field="note", old="first", new="") | {"undoes": "chg_1"}]
        u = changes.Undo(log)
        self.assertEqual((self.can(log), u.undone), ([], {"chg_1": log[1]["at"]}))

    def test_the_count_is_of_the_latest_20_each_and_leaves_out_what_cannot_be_taken_back(self):
        log = [line(i, "triage", role=f"r{i}") for i in range(25)] + [line(100, "claude", role="x"), line(101, "research", object="event", key="e", field="deleted", old="s", new=None),
                                                                      line(102, "you", role="r24", old="skipped", new="new") | {"undoes": "chg_24"}, line(103, "you", role="r2") | {"undoes": "chg_2"}]
        self.assertEqual(changes.taken_back(log), {"gus": {"of": 20, "undone": 1}, "claude": {"of": 1, "undone": 0}})


class Undoing(unittest.TestCase):
    """server.undo puts each kind of thing back, as your change, and marks the line it took back."""

    def setUp(self):
        d = self.dir = Path(tempfile.mkdtemp())
        self.f = {n: d / f"{n}.json" for n in ("jobs", "companies", "events", "people", "moves")}
        self.write("jobs", {"a": {"company": "Acme", "title": "Product Manager", "url": "https://x/a", "stage": "new", "score": 3, "source": "board"}})
        self.write("companies", {"Acme": {"status": "watched", "fit": 8}})
        self.write("events", {})
        self.write("people", {})
        self.write("moves", {})
        (d / "watchlist.csv").write_text("company,ats,slug,sector\nAcme,greenhouse,acme,\n")
        patches = [(server, "JOBS", "jobs"), (server, "COMPANIES", "companies"), (changes, "JOBS", "jobs"), (changes, "COMPANIES", "companies"), (changes, "EVENTS", "events"),
                   (changes, "PEOPLE", "people"), (C, "COMPANIES", "companies"), (E, "EVENTS", "events"), (A, "EVENTS", "events"), (A, "PEOPLE", "people"), (A, "MOVES", "moves")]
        for target, attr, name in patches:
            p = mock.patch.object(target, attr, self.f[name])
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(C, "watchlist_path", lambda: d / "watchlist.csv")
        p.start()
        self.addCleanup(p.stop)

    def write(self, name, data):
        self.f[name].write_text(json.dumps(data))

    def stored(self, name):
        return json.loads(self.f[name].read_text())

    def log(self):
        return changes.all_changes(self.f["jobs"])

    def gus_did(self, edit, why="Finding new companies"):
        """A research run that edits the files itself; returns the lines it left."""
        before = len(self.log())
        with changes.watching("research", why):
            edit()
        return self.log()[before:]

    def test_a_role_claude_moved_goes_back_as_your_change_that_says_what_it_undid(self):
        server.update_job({"id": "a", "stage": "applied"}, "claude", "you applied on Friday")
        [moved] = self.log()
        self.assertEqual(server.undo({"id": moved["id"]}), {"ok": True, "undone": 1})
        back = self.log()[-1]
        self.assertEqual(self.stored("jobs")["a"]["stage"], "new")
        self.assertEqual((back["actor"], back["old"], back["new"], back["undoes"], back["reason"]), ("you", "applied", "new", moved["id"], "Undid what Claude did"))
        self.assertIn("error", server.undo({"id": moved["id"]}))  # not twice
        self.assertIn("error", server.undo({"id": back["id"]}))   # and your own change has no Undo
        self.assertEqual(len(self.log()), 2)

    def test_news_gus_added_is_dismissed_and_a_person_is_closed(self):
        def edit():
            self.write("events", {"acme:funding:2026-01-01": {"account": "Acme", "type": "funding", "summary": "Series B", "date": "2026-01-01", "url": "https://x/b"}})
            self.write("people", {"sam-jones@acme": {"name": "Sam Jones", "company": "Acme", "stage": "mapped"}})
        news, person = self.gus_did(edit)
        self.assertEqual(server.undo({"ids": [news["id"], person["id"]]}), {"ok": True, "undone": 2})
        self.assertTrue(self.stored("events")["acme:funding:2026-01-01"].get("closed"))
        self.assertEqual(self.stored("people")["sam-jones@acme"]["stage"], "closed")
        marks = {c["undoes"]: (c["object"], c["field"], c["actor"]) for c in self.log() if c.get("undoes")}
        self.assertEqual(marks, {news["id"]: ("event", "dismissed", "you"), person["id"]: ("person", "stage", "you")})

    def test_a_company_gus_added_is_removed_for_good(self):
        def edit():
            self.write("companies", self.stored("companies") | {"Borealis": {"status": "candidate"}})
        [added] = self.gus_did(edit)
        self.assertEqual(server.undo({"id": added["id"]})["undone"], 1)
        c = self.stored("companies")["Borealis"]
        self.assertEqual((c["status"], c["vetoed"]), ("rejected", True))
        self.assertEqual([(x["field"], x["undoes"]) for x in self.log() if x.get("undoes")], [("removed", added["id"])])

    def test_a_tier_claude_set_goes_back_and_a_tier_gus_worked_out_is_unset(self):
        def claude():
            server.update_account({"name": "Acme", "tier": "C"})
        with changes.watching("claude", "it has stopped hiring"):
            claude()
        [tier] = self.log()
        self.assertEqual((tier["old"], tier["new"]), ("A", "C"))
        server.undo({"id": tier["id"]})
        self.assertEqual(self.stored("companies")["Acme"]["tier"], "A")

    def test_something_changed_since_is_refused_and_says_so(self):
        server.update_job({"id": "a", "stage": "applied"}, "claude", "you applied")
        [moved] = self.log()
        server.update_job({"id": "a", "stage": "interviewing"})
        out = server.undo({"id": moved["id"]})
        self.assertIn("something has changed it since", out["error"])
        self.assertEqual(self.stored("jobs")["a"]["stage"], "interviewing")


if __name__ == "__main__":
    unittest.main()
