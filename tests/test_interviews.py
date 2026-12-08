"""After an interview (radar/interviews.py): what waits under Follow-ups, when, and what each button does."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from radar import ai, interviews as I

NOW = datetime(2026, 11, 10, 9, tzinfo=timezone.utc)
JOB = {"company": "Acme", "title": "PM", "stage": "interviewing"}


def meeting(days_ago, hour=14, account="Acme", **more):
    start = (NOW - timedelta(days=days_ago)).replace(hour=hour)
    return {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(), "account": account, **more}


class Waiting(unittest.TestCase):
    def row(self, job=None, meetings=None, now=NOW):
        return I.waiting_for({"id": "j", **(job or JOB)}, {"m": meeting(1)} if meetings is None else meetings, now)

    def test_an_invite_that_has_ended_asks_for_a_thank_you(self):
        r = self.row()
        self.assertEqual((r["key"], r["days"], r["phase"], r["draft"]), ("m", 1, "thanks", ""))

    def test_nothing_before_the_interview_or_without_one(self):
        self.assertIsNone(self.row(meetings={"m": meeting(-1)}))
        self.assertIsNone(self.row(meetings={}))

    def test_only_roles_you_are_interviewing_for(self):
        self.assertIsNone(self.row(job={**JOB, "stage": "applied"}))

    def test_another_companys_or_a_cancelled_invite_doesnt_count(self):
        self.assertIsNone(self.row(meetings={"m": meeting(1, account="Other Co")}))
        self.assertIsNone(self.row(meetings={"m": meeting(1, cancelled=True)}))
        self.assertIsNone(self.row(meetings={"m": meeting(1, account=None)}))

    def test_company_names_match_as_they_do_elsewhere(self):
        self.assertTrue(self.row(meetings={"m": meeting(1, account="Acme Ltd")}))

    def test_one_you_told_gus_about_counts(self):
        r = self.row(job={**JOB, "interviews": [{"key": "hand:x", "at": NOW.isoformat()}]}, meetings={})
        self.assertEqual((r["key"], r["days"]), ("hand:x", 0))

    def test_the_latest_interview_is_the_one_that_waits(self):
        job = {**JOB, "interviews": [{"key": "old", "at": (NOW - timedelta(days=9)).isoformat(), "thanked": "x", "nudged": "x"}]}
        self.assertEqual(self.row(job=job)["key"], "m")

    def test_sent_thank_you_stops_waiting_until_it_goes_quiet(self):
        job = {**JOB, "interviews": [{"key": "m", "at": meeting(1)["end"], "debrief": "Went well", "thanks": "Hi", "thanked": "x"}]}
        self.assertIsNone(self.row(job=job))
        later = self.row(job=job, now=NOW + timedelta(days=4))
        self.assertEqual((later["phase"], later["days"], later["debrief"], later["draft"]), ("nudge", 5, "Went well", ""))

    def test_no_check_in_when_another_interview_is_booked(self):
        self.assertIsNone(self.row(meetings={"m": meeting(6), "next": meeting(-2)}))
        self.assertEqual(self.row(meetings={"m": meeting(1), "next": meeting(-2)})["phase"], "thanks")

    def test_done_or_long_ago_stops_it(self):
        self.assertIsNone(self.row(job={**JOB, "interviews": [{"key": "m", "at": meeting(1)["end"], "done": "x"}]}))
        self.assertIsNone(self.row(meetings={"m": meeting(I.STALE_DAYS + 1)}))

    def test_a_date_only_invite_counts_once_the_day_is_over(self):
        self.assertIsNone(self.row(meetings={"m": {"start": "2026-11-10", "account": "Acme"}}))
        self.assertEqual(self.row(meetings={"m": {"start": "2026-11-09", "account": "Acme"}})["days"], 1)

    def test_most_recent_first(self):
        jobs = {"a": {**JOB, "company": "Old Co"}, "b": JOB}
        rows = I.waiting(jobs, {"m": meeting(1), "o": meeting(3, account="Old Co")}, NOW)
        self.assertEqual([r["id"] for r in rows], ["b", "a"])


class Act(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.jobs, self.meetings, prompt = d / "jobs.json", d / "meetings.json", d / "follow_up.md"
        self.jobs.write_text(json.dumps({"j": dict(JOB)}))
        self.meetings.write_text(json.dumps({"m": meeting(1)}))
        prompt.write_text("Kind: {{KIND}}\n{{TITLE}} at {{COMPANY}}, {{WHEN}}\n## Debrief\n{{DEBRIEF}}\n{{PROFILE}}")
        self.asked = []
        self.says = lambda prompt, **k: self.asked.append(prompt) or '{"draft": " Hi Sam, thank you. "}'
        for p in (mock.patch.object(I, "JOBS", self.jobs), mock.patch.object(I, "MEETINGS", self.meetings), mock.patch.object(I, "PROMPT", prompt),
                  mock.patch.object(I, "PROFILE", d / "profile.md"), mock.patch.object(ai, "run", lambda *a, **k: self.says(*a, **k))):
            p.start()
            self.addCleanup(p.stop)

    def act(self, action, now=NOW, **more):
        return I.act({"id": "j", "key": "m", "action": action, **more}, now)

    def saved(self):
        return json.loads(self.jobs.read_text())["j"].get("interviews") or []

    def test_notes_are_saved_and_a_thank_you_drafted_from_them(self):
        out = self.act("debrief", text="  Met Sam. Asked about pricing.  ")
        self.assertEqual(out, {"ok": True, "draft": "Hi Sam, thank you."})
        rec = self.saved()[0]
        self.assertEqual((rec["key"], rec["debrief"], rec["thanks"]), ("m", "Met Sam. Asked about pricing.", "Hi Sam, thank you."))
        self.assertIn("Kind: thank-you\nPM at Acme, yesterday\n## Debrief\nMet Sam. Asked about pricing.", self.asked[0])
        self.assertEqual(I.waiting_for({"id": "j", **json.loads(self.jobs.read_text())["j"]}, {"m": meeting(1)}, NOW)["draft"], "Hi Sam, thank you.")

    def test_empty_notes_are_refused_and_nothing_is_asked(self):
        self.assertIn("error", self.act("debrief", text="  "))
        self.assertEqual(self.asked, [])

    def test_notes_survive_when_ai_cant_draft(self):
        for failure, says in ((ai.BudgetReached("Daily AI limit of $1 reached"), "Daily AI limit"), (ai.LoginExpired("x"), "Sign in again"),
                              (RuntimeError("boom"), "Try again")):
            def fail(*a, failure=failure, **k):
                raise failure
            self.says = fail
            out = self.act("debrief", text="Met Sam.")
            self.assertTrue(out["ok"])
            self.assertIn(says, out["no_draft"])
            self.assertEqual(self.saved()[0]["debrief"], "Met Sam.")
            self.assertNotIn("thanks", self.saved()[0])

    def test_a_reply_that_isnt_a_draft_is_never_saved(self):
        self.says = lambda *a, **k: "Sorry, I can't."
        self.assertIn("no_draft", self.act("debrief", text="Met Sam."))
        self.assertNotIn("thanks", self.saved()[0])

    def test_sent_ends_the_thank_you_and_the_check_in_comes_later(self):
        self.act("debrief", text="Met Sam.")
        self.assertEqual(self.act("sent"), {"ok": True})
        self.assertTrue(self.saved()[0]["thanked"])
        self.assertIn("error", self.act("sent"))  # nothing is waiting now
        later = NOW + timedelta(days=5)
        self.says = lambda prompt, **k: self.asked.append(prompt) or '{"draft": "Any news?"}'
        self.assertEqual(self.act("draft", now=later), {"ok": True, "draft": "Any news?"})
        self.assertIn("Kind: check-in", self.asked[-1])
        self.act("sent", now=later)
        self.assertTrue(self.saved()[0]["nudged"])
        self.assertIsNone(I.waiting_for({"id": "j", **json.loads(self.jobs.read_text())["j"]}, {"m": meeting(1)}, later))

    def test_done_ends_it(self):
        self.act("done")
        self.assertTrue(self.saved()[0]["done"])
        self.assertEqual(I.waiting(json.loads(self.jobs.read_text()), {"m": meeting(1)}, NOW), [])

    def test_i_had_an_interview_adds_one_and_pressing_twice_doesnt_add_two(self):
        self.meetings.write_text("{}")
        key = I.act({"id": "j", "action": "had"}, NOW)["key"]
        self.assertTrue(key.startswith("hand:"))
        self.assertEqual(I.act({"id": "j", "action": "had"}, NOW)["key"], key)
        self.assertEqual(len(self.saved()), 1)
        self.assertEqual(I.act({"id": "j", "key": key, "action": "debrief", "text": "Met Sam."}, NOW)["draft"], "Hi Sam, thank you.")

    def test_refuses_a_role_not_at_interviewing_a_stale_key_or_an_unknown_action(self):
        self.assertIn("error", I.act({"id": "nope", "action": "had"}, NOW))
        self.assertIn("error", I.act({"id": "j", "key": "other", "action": "sent"}, NOW))
        self.assertIn("error", self.act("delete"))
        self.assertIn("error", self.act("draft"))  # no notes to draft from yet
        self.jobs.write_text(json.dumps({"j": {**JOB, "stage": "applied"}}))
        self.assertIn("Interviewing", I.act({"id": "j", "action": "had"}, NOW)["error"])


if __name__ == "__main__":
    unittest.main()
