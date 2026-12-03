"""The log of changes to your roles (radar/changes.py): what the cockpit and triage write to it, and what reads it back.
Claude's side, the reason it must give and list_changes, is in test_mcp."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radar import changes, events as E, schema, server, triage


def role(i, **more):
    return {"id": i, "company": "Acme", "title": "Product Manager", "location": "London", "url": "https://x/" + i, "stage": "new", **more}


class Log(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.jobs = self.dir / "jobs.json"
        self.jobs.write_text(json.dumps({"a": role("a", stage="applied", note="Spoke to Sam at the meetup"), "b": role("b")}))
        p = mock.patch.object(server, "JOBS", self.jobs)
        p.start()
        self.addCleanup(p.stop)

    def logged(self):
        return changes.all_changes(self.jobs)

    def test_it_sits_beside_the_jobs_it_records(self):
        server.update_job({"id": "b", "stage": "shortlisted"})
        self.assertTrue((self.dir / "changes.jsonl").exists())

    def test_a_cockpit_change_is_yours_one_line_a_field(self):
        server.update_job({"id": "a", "stage": "skipped", "skip_reason": "pay"})
        self.assertEqual([(c["role"], c["field"], c["old"], c["new"], c["actor"]) for c in self.logged()],
                         [("a", "stage", "applied", "skipped", "you"), ("a", "skip_reason", None, "pay", "you")])
        self.assertNotIn("reason", self.logged()[0])

    def test_a_replaced_note_keeps_its_old_text(self):
        server.update_job({"id": "a", "note": "Sam left"})
        c = self.logged()[0]
        self.assertEqual((c["field"], c["old"], c["new"]), ("note", "Spoke to Sam at the meetup", "Sam left"))

    def test_nothing_is_logged_when_nothing_changed(self):
        server.update_job({"id": "a", "stage": "applied", "note": "Spoke to Sam at the meetup"})
        server.update_job({"id": "b", "note": ""})  # no note before, none after
        server.update_job({"id": "b", "title": "Something else"})  # refused: the ad's own words aren't yours to change
        self.assertEqual(self.logged(), [])

    def test_claude_and_its_reason_are_recorded(self):
        server.update_job({"id": "b", "stage": "shortlisted"}, actor="claude", why="the user asked")
        self.assertEqual((self.logged()[0]["actor"], self.logged()[0]["reason"]), ("claude", "the user asked"))

    def test_the_cockpit_gets_the_last_week_newest_first_with_each_role_named(self):
        server.update_job({"id": "b", "stage": "shortlisted"})
        server.update_job({"id": "b", "stage": "preparing"})
        old = changes.diff("a", {"stage": "new"}, {"stage": "applied"}, "you", at="2020-01-01T09:00:00+00:00")
        changes.append(old, self.jobs)
        out = server.recent_changes()
        self.assertEqual([(c["new"], c["title"], c["company"]) for c in out["changes"]], [("preparing", "Product Manager", "Acme"), ("shortlisted", "Product Manager", "Acme")])
        self.assertEqual(out["total"], 2)

    def test_a_line_cut_off_part_way_is_left_out(self):
        server.update_job({"id": "b", "stage": "shortlisted"})
        with open(self.dir / "changes.jsonl", "a") as f:
            f.write('{"id": "chg_')
        self.assertEqual(len(self.logged()), 1)

    def test_ids_sort_in_the_order_made(self):
        a = changes.diff("a", {}, {"note": "x"}, "you", at="2026-11-14T09:00:00+00:00")[0]["id"]
        b = changes.diff("a", {}, {"note": "y"}, "you", at="2026-11-15T08:00:00+00:00")[0]["id"]
        self.assertRegex(a, r"^chg_20261114T090000_[0-9a-f]{4}$")
        self.assertLess(a, b)


class TriageSkips(unittest.TestCase):
    def test_a_role_scoring_under_5_is_skipped_with_its_score_as_the_reason_and_no_history(self):
        d = Path(tempfile.mkdtemp())
        jobs, companies = d / "jobs.json", d / "companies.json"
        jobs.write_text(json.dumps({"a": role("a", score=None), "b": role("b", score=None)}))
        companies.write_text("{}")
        patches = [(triage, "JOBS", jobs), (triage, "COMPANIES", companies), (triage, "notify", mock.Mock()),
                   (triage, "load_config", lambda: {"notify_min_score": 8}), (E, "JOBS", jobs), (E, "EVENTS", d / "events.json"),
                   (E, "COMPANIES", companies), (E, "MOVES", d / "moves.json"), (E, "SIGNALS", d / "signals.json")]
        for target, attr, value in patches:
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        profile = d / "profile.md"
        profile.write_text("Made-up candidate")
        reply = json.dumps([{"id": "a", "score": 3, "why": "Wrong area"}, {"id": "b", "score": 7, "why": "Close"}])
        with mock.patch.object(triage.ai, "run", return_value=reply):
            triage.score_batch(profile, list(json.loads(jobs.read_text()).values()))
        self.assertEqual([(c["role"], c["old"], c["new"], c["actor"], c["reason"]) for c in changes.all_changes(jobs)],
                         [("a", "new", "skipped", "triage", "scored 3/10")])
        self.assertNotIn("history", json.loads(jobs.read_text())["a"])  # history is what you did: "You skipped this" depends on it


class Watching(unittest.TestCase):
    """Companies, news and people: what differs after a piece of work is logged, whoever did it and by whatever route."""

    def setUp(self):
        d = self.dir = Path(tempfile.mkdtemp())
        self.files = {n: d / f"{n}.json" for n in ("jobs", "companies", "events", "people")}
        self.write("companies", {"Acme": {"status": "watched", "fit": 8}, "Borealis": {"status": "candidate"}})
        self.write("events", {"acme:funding:2026-01-01": {"account": "Acme", "type": "funding", "summary": "Series B", "date": "2026-01-01"},
                              "role:gh:acme:1": {"account": "Acme", "type": "role_posted", "summary": "Senior PM"}})
        self.write("people", {"sam-jones@acme": {"name": "Sam Jones", "company": "Acme"}})
        for name, f in (("JOBS", "jobs"), ("COMPANIES", "companies"), ("EVENTS", "events"), ("PEOPLE", "people")):
            p = mock.patch.object(changes, name, self.files[f])
            p.start()
            self.addCleanup(p.stop)

    def write(self, name, data):
        self.files[name].write_text(json.dumps(data))

    def stored(self, name):
        return json.loads(self.files[name].read_text())

    def logged(self):
        return [(c["object"], c["key"], c["field"], c["old"], c["new"], c["actor"]) for c in changes.all_changes(self.files["jobs"])]

    def test_an_agent_that_edits_the_files_itself_is_still_logged(self):
        with changes.watching("research", "Catching up on your companies"):
            c = self.stored("companies")
            c["Acme"]["fit"] = 6  # tier A to C, though no tier is stored
            c["Borealis"]["status"] = "watched"
            c["Cinder"] = {"status": "candidate"}
            self.write("companies", c)
            self.write("events", {**self.stored("events"), "acme:launch:2026-02-01": {"account": "Acme", "type": "launch", "summary": "Shipped v2"}})
            self.write("people", {**self.stored("people"), "ada-li@acme": {"name": "Ada Li", "company": "Acme"}})
        self.assertEqual(sorted(self.logged()), sorted([
            ("company", "Acme", "tier", "A", "C", "research"), ("company", "Borealis", "status", "candidate", "watched", "research"),
("company", "Cinder", "added", None, "candidate", "research"),
            ("event", "acme:launch:2026-02-01", "added", None, "Shipped v2", "research"), ("person", "ada-li@acme", "added", None, "Ada Li", "research")]))
        self.assertEqual({c["reason"] for c in changes.all_changes(self.files["jobs"])}, {"Catching up on your companies"})
        self.assertEqual(schema.check_changes(self.dir / "changes.jsonl"), [])

    def test_nothing_changed_logs_nothing_and_a_roles_own_event_is_not_news(self):
        with changes.watching("scan"):
            e = self.stored("events")
            e["role:gh:acme:1"]["closed"] = "2026-02-01"
            e["role:gh:acme:2"] = {"account": "Acme", "type": "role_posted", "summary": "Group PM"}
            self.write("events", e)
        self.assertEqual(self.logged(), [])

    def test_what_you_did_during_a_run_is_yours_alone(self):
        with changes.watching("scan", "Full run"):
            with changes.watching("you"):
                self.write("people", {"sam-jones@acme": {"name": "Sam Jones", "company": "Acme", "stage": "contacted"}})
            self.write("companies", {**self.stored("companies"), "Acme": {"status": "watched", "fit": 8, "favourite": True}})
        self.assertEqual(self.logged(), [("person", "sam-jones@acme", "stage", "mapped", "contacted", "you"),
                                         ("company", "Acme", "favourite", None, True, "scan")])

    def test_a_removed_company_says_only_that_and_a_dismissed_event_and_a_note_are_logged(self):
        with changes.watching("you"):
            self.write("companies", {"Acme": {"status": "rejected", "vetoed": True}, "Borealis": {"status": "candidate"}})
            e = self.stored("events")
            e["acme:funding:2026-01-01"]["closed"] = "2026-02-01"
            self.write("events", e)
            self.write("people", {"sam-jones@acme": {"name": "Sam Jones", "company": "Acme", "note": "Met at a meetup"}})
        self.assertEqual(self.logged(), [("company", "Acme", "removed", None, True, "you"),
                                         ("event", "acme:funding:2026-01-01", "dismissed", None, True, "you"),
                                         ("person", "sam-jones@acme", "note", None, "Met at a meetup", "you")])

    def test_each_line_reads_without_opening_anything(self):
        with changes.watching("you"):
            e = self.stored("events")
            e["acme:funding:2026-01-01"]["closed"] = "2026-02-01"
            self.write("events", e)
            self.write("people", {"sam-jones@acme": {"name": "Sam Jones", "company": "Acme", "stage": "replied"}})
        got = {c["object"]: (c["company"], c["title"]) for c in changes.named(changes.all_changes(self.files["jobs"]), {})}
        self.assertEqual(got, {"event": ("Acme", "Series B"), "person": ("Acme", "Sam Jones")})

    def test_work_that_fails_still_logs_what_it_did_and_a_broken_log_never_breaks_the_work(self):
        with self.assertRaises(RuntimeError):
            with changes.watching("research"):
                self.write("companies", {**self.stored("companies"), "Cinder": {"status": "candidate"}})
                raise RuntimeError("the run stopped")
        self.assertEqual(self.logged(), [("company", "Cinder", "added", None, "candidate", "research")])
        with mock.patch.object(changes, "snapshot", side_effect=OSError):
            with changes.watching("you"):
                pass


class Schema(unittest.TestCase):
    def test_a_line_about_a_company_is_checked_against_its_own_fields(self):
        d = Path(tempfile.mkdtemp())
        line = {"id": "chg_1", "at": "2026-01-01T00:00:00+00:00", "object": "company", "key": "Acme", "field": "tier", "old": "B", "new": "A", "actor": "claude"}
        (d / "changes.jsonl").write_text("\n".join(json.dumps(c) for c in (line, {**line, "field": "stage"}, {**line, "object": "move"},
                                                                          {k: v for k, v in line.items() if k != "key"})) + "\n")
        errs = schema.check(d)["changes"]
        self.assertEqual([e.split(":")[0] for e in errs], ["line 2", "line 3", "line 4"])

    def test_the_log_is_checked_line_by_line(self):
        d = Path(tempfile.mkdtemp())
        good = changes.diff("a", {}, {"note": "x"}, "claude", "asked")
        lines = [json.dumps(c) for c in good] + ["not json", json.dumps({**good[0], "field": "score"}),
                                                 json.dumps({**good[0], "actor": "robot"}), json.dumps({k: v for k, v in good[0].items() if k != "reason"})]
        (d / "changes.jsonl").write_text("\n".join(lines) + "\n")
        errs = schema.check(d)["changes"]
        self.assertEqual(len(errs), 4)
        self.assertTrue(errs[0].startswith("line 2"))
        self.assertIn("needs a reason", errs[3])


if __name__ == "__main__":
    unittest.main()
