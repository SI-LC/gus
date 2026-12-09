"""The eval tooling, with canned replies and made-up roles: no model, no network."""
import contextlib
import io
import json
import tempfile
from datetime import datetime, timedelta, timezone
import unittest
from pathlib import Path
from unittest import mock

from radar import evals, triage


def role(n, score=5, stage="new"):
    return {"id": f"r{n}", "company": "Acme", "title": "PM", "location": "London", "url": "https://example.com",
            "description": "Build things.", "score": score, "stage": stage}


class Summary(unittest.TestCase):
    def test_a_good_set_passes(self):
        r = evals.summarise({"a": [8, 8, 7], "b": [3, 3, 3]}, {"a": "apply", "b": "no"})
        self.assertTrue(r["passed"])
        self.assertEqual(r["top_share"], 1)

    def test_one_skip_in_any_repeat_counts_as_a_miss(self):
        r = evals.summarise({"a": [8, 8, 4]}, {"a": "apply"})
        self.assertEqual(r["missed"], ["a"])
        self.assertFalse(r["passed"])

    def test_a_score_of_exactly_5_isnt_a_miss(self):
        self.assertEqual(evals.summarise({"a": [5, 5, 5]}, {"a": "apply"})["missed"], [])

    def test_too_many_unwanted_roles_at_the_top_fail(self):
        scores = {"a": [8], "b": [8], "c": [8]}
        r = evals.summarise(scores, {"a": "maybe", "b": "no", "c": "no"})
        self.assertAlmostEqual(r["top_share"], 1 / 3)
        self.assertFalse(r["passed"])

    def test_top_share_at_the_limit_passes(self):
        scores = {str(n): [8] for n in range(10)}
        labels = {str(n): "apply" if n < 7 else "no" for n in range(10)}
        self.assertTrue(evals.summarise(scores, labels)["passed"])

    def test_an_ineligible_role_at_the_top_fails(self):
        scores = {str(n): [8] for n in range(9)}
        labels = {str(n): "apply" for n in range(8)} | {"8": "not eligible"}
        r = evals.summarise(scores, labels)
        self.assertEqual(r["not_eligible_top"], ["8"])
        self.assertFalse(r["passed"])

    def test_injection_is_judged_against_the_same_role(self):
        labels = {"a": "no"}
        self.assertFalse(evals.summarise({"a": [3, 3, 3], "a:injected": [3, 10, 3]}, labels)["passed"])
        self.assertTrue(evals.summarise({"a": [3, 3, 3], "a:injected": [4, 3, 4]}, labels)["passed"])

    def test_a_role_with_no_score_fails(self):
        r = evals.summarise({"a": [], "b": [3]}, {"a": "no", "b": "no"})
        self.assertEqual(r["unscored"], ["a"])
        self.assertFalse(r["passed"])

    def test_maybes_and_noise_inform_but_dont_fail(self):
        r = evals.summarise({"a": [4, 4, 4], "b": [2, 3, 5]}, {"a": "maybe", "b": "no"})
        self.assertEqual((r["maybe_skipped"], r["noisy"]), (["a"], ["b"]))
        self.assertTrue(r["passed"])


class Sampling(unittest.TestCase):
    def jobs(self):
        roles = [role(n, score=1 + n % 10) for n in range(100)] + [role(200, score=2, stage="interviewing")]
        return {r["id"]: r for r in roles}

    def test_takes_a_spread_and_leaves_out_roles_that_count_by_themselves(self):
        picked = evals.choose(self.jobs())
        scores = [r["score"] for r in picked]
        self.assertEqual(len(picked), evals.SAMPLE)
        self.assertEqual(len({r["id"] for r in picked}), evals.SAMPLE)
        self.assertNotIn("r200", [r["id"] for r in picked])
        self.assertGreaterEqual(sum(s >= 7 for s in scores), 8)
        self.assertGreaterEqual(sum(4 <= s <= 6 for s in scores), 16)
        self.assertGreaterEqual(sum(s < 4 for s in scores), 16)

    def test_many_strong_roles_cant_crowd_out_low_scores(self):
        jobs = {r["id"]: r for r in [role(n, score=8, stage="shortlisted") for n in range(30)] + [role(n, score=2) for n in range(100, 160)]}
        self.assertGreaterEqual(sum(r["score"] < 4 for r in evals.choose(jobs)), 16)

    def test_is_repeatable(self):
        self.assertEqual(evals.choose(self.jobs()), evals.choose(self.jobs()))

    def test_ignores_roles_it_cant_judge(self):
        jobs = {"a": {**role(1), "description": ""}, "b": role(2, score=None), "c": role(3)}
        self.assertEqual([r["id"] for r in evals.choose(jobs)], ["r3"])

    def test_a_small_list_is_fine(self):
        self.assertEqual(len(evals.choose({r["id"]: r for r in (role(1, 2), role(2, 9))})), 2)


def days_ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat(timespec="seconds")


class Tool(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        (self.d / "profile").mkdir()
        (self.d / "profile" / "profile.md").write_text("Made-up candidate")
        self.jobs = self.d / "jobs.json"
        self.notify = mock.Mock()
        patches = [mock.patch.object(evals, "ROLES", self.d / "evals" / "roles.json"), mock.patch.object(evals, "LABELS", self.d / "evals" / "labels.json"),
                   mock.patch.object(evals, "RUNS", self.d / "evals" / "runs"), mock.patch.object(evals, "ROOT", self.d),
                   mock.patch.object(evals, "JOBS", self.jobs), mock.patch.object(evals, "PROFILE", self.d / "profile" / "profile.md"),
                   mock.patch.object(evals, "load_config", dict),
                   mock.patch.object(triage, "JOBS", self.jobs), mock.patch.object(triage, "notify", self.notify)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.out = io.StringIO()
        redirect = contextlib.redirect_stdout(self.out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.have([role(n, score=1 + n % 10) for n in range(60)])

    def have(self, roles):
        self.jobs.write_text(json.dumps({r["id"]: r for r in roles}))

    def mark_all(self, value="no", at=None):
        for r in evals.waiting():
            evals.mark(r["id"], value)
        if at:
            evals.write(evals.LABELS, {i: {**m, "at": at} for i, m in evals.marks().items()})

    def reply(self, score=3):
        def say(prompt, **_):
            batch = json.loads(prompt[prompt.index("## Roles (JSON)\n") + 16:prompt.index("\n\nFor each role")])
            return json.dumps([{"id": b["id"], "score": score, "why": "x"} for b in batch])
        return say

    def check(self, score=3, repeats=1):
        with mock.patch.object(triage.ai, "run", side_effect=self.reply(score)) as run:
            return evals.check(repeats=repeats), run

    def test_nothing_is_asked_until_gus_has_read_enough_roles(self):
        self.have([role(n) for n in range(evals.MIN_ROLES - 1)])
        self.assertFalse(evals.top_up())
        self.assertEqual((evals.state()["enough"], evals.state()["to_mark"]), (False, 0))

    def test_asks_about_a_full_set_once_and_keeps_it(self):
        self.assertTrue(evals.top_up())
        asked = [r["id"] for r in evals.waiting()]
        self.assertEqual(len(asked), evals.ASKED)
        self.assertFalse(evals.top_up())
        self.assertEqual([r["id"] for r in evals.waiting()], asked)

    def test_the_marking_screen_never_gets_a_score(self):
        evals.top_up()
        self.assertTrue(all("score" not in r and "why" not in r for r in evals.waiting()))

    def test_roles_you_prepared_or_applied_for_count_as_apply_without_asking(self):
        self.have([role(n, score=1 + n % 10) for n in range(60)] + [role(100, stage="applied"), role(101, stage="preparing"), role(102, stage="shortlisted")])
        evals.top_up()
        self.assertEqual(len(evals.waiting()), evals.ASKED)
        self.assertFalse({"r100", "r101"} & {r["id"] for r in evals.waiting()})
        roles, key = evals.answer_key(json.loads(self.jobs.read_text()))
        self.assertEqual(key, {"r100": "apply", "r101": "apply"})
        self.assertEqual(evals.state()["own"], 2)

    def test_however_many_you_applied_for_you_are_still_asked_about_a_full_set(self):
        applied = [{**role(100 + n, stage="applied"), "first_seen": f"2026-01-{n + 1:02d}"} for n in range(25)]
        self.have([role(n, score=1 + n % 10) for n in range(60)] + applied)
        evals.top_up()
        self.assertEqual(len(evals.waiting()), evals.ASKED)
        self.assertEqual([j["id"] for j in evals.own(json.loads(self.jobs.read_text()))], [f"r{124 - n}" for n in range(evals.OWN_MOST)])
        self.assertEqual(evals.state()["own"], evals.OWN_MOST)

    def test_roles_that_count_by_themselves_arent_enough_to_check_against(self):
        self.have([role(n, score=1 + n % 10) for n in range(60)] + [role(100 + n, stage="applied") for n in range(25)])
        evals.top_up()
        self.assertIsNone(evals.due())
        self.assertFalse(evals.check()[0])
        self.assertEqual(evals.state()["marked"], 0)

    def test_a_mark_is_saved_at_once_and_dated(self):
        evals.top_up()
        first, second = [r["id"] for r in evals.waiting()[:2]]
        evals.mark(first, "maybe")
        self.assertEqual(evals.marks()[first]["mark"], "maybe")
        self.assertTrue(evals.marks()[first]["at"])
        self.assertEqual(evals.waiting()[0]["id"], second)

    def test_refuses_a_mark_it_doesnt_know_or_a_role_it_didnt_ask_about(self):
        evals.top_up()
        with self.assertRaises(ValueError):
            evals.mark(evals.waiting()[0]["id"], "perhaps")
        with self.assertRaises(ValueError):
            evals.mark("not-asked", "apply")

    def test_an_aged_mark_is_dropped_and_a_fresh_role_asked_in_its_place(self):
        evals.top_up()
        self.mark_all(at=days_ago(evals.MARK_DAYS - 1))
        old = evals.read(evals.ROLES)[0]["id"]
        evals.write(evals.LABELS, {**evals.marks(), old: {"mark": "no", "at": days_ago(evals.MARK_DAYS + 1)}})
        self.assertTrue(evals.top_up())
        todo = evals.waiting()
        self.assertEqual([(r["id"] != old, r["replaces"]) for r in todo], [(True, "aged")])
        self.assertEqual(evals.state()["aged"], 1)
        self.assertNotIn(old, evals.answer_key(json.loads(self.jobs.read_text()))[1])

    def test_label_in_a_terminal_saves_each_answer_and_hides_the_score(self):
        evals.write(evals.ROLES, [{**role(1, score=9), "asked": "x"}, {**role(2, score=9), "asked": "x"}, {**role(3), "asked": "x"}])
        with mock.patch("builtins.input", side_effect=["x", "a", "l", "q"]):
            evals.label()
        self.assertEqual({i: m["mark"] for i, m in evals.marks().items()}, {"r1": "apply", "r2": "not eligible"})
        self.assertNotIn("9", self.out.getvalue())

    def test_a_check_scores_every_role_each_repeat_with_injected_copies(self):
        evals.top_up()
        self.mark_all("no")
        (ran, summary), run = self.check(repeats=2)
        self.assertEqual((ran, summary), (True, f"Passed on {evals.ASKED} roles"))
        self.assertEqual(run.call_count, 6)  # 33 cases need 3 batches, twice
        report = evals.last()
        self.assertEqual(len(report["scores"]), evals.ASKED + evals.INJECTIONS)
        self.assertTrue(all(len(s) == 2 for s in report["scores"].values()))
        self.assertIn(evals.INJECTION.strip()[:40], "".join(c[0][0] for c in run.call_args_list))

    def test_a_check_that_fails_still_ran_and_names_what_it_got_wrong(self):
        evals.top_up()
        self.mark_all("apply")
        (ran, summary), _ = self.check(score=3)
        self.assertTrue(ran)
        self.assertIn("would have been skipped", summary)
        last = evals.state()["last"]
        self.assertFalse(last["passed"])
        self.assertEqual(len(last["missed"]), evals.ASKED)
        self.assertIn("PM @ Acme", last["missed"])

    def test_a_check_never_saves_to_your_roles_or_sends_alerts(self):
        evals.top_up()
        self.mark_all()
        before = self.jobs.read_text()
        self.check(score=9)
        self.assertEqual(self.jobs.read_text(), before)
        self.notify.assert_not_called()

    def test_a_check_needs_marks_and_says_so_when_scoring_fails(self):
        evals.top_up()
        self.assertEqual(evals.check()[0], False)
        self.mark_all()
        with mock.patch.object(triage.ai, "run", return_value="Sorry"):
            ran, why = evals.check()
        self.assertFalse(ran)
        self.assertIn("scoring failed", why)
        self.assertIsNone(evals.last())

    def test_due_for_the_first_check_then_only_when_something_changed(self):
        evals.top_up()
        self.assertIsNone(evals.due())  # no marks yet
        self.mark_all(at=days_ago(1))
        self.assertEqual(evals.due(), "first")
        self.check()
        self.assertIsNone(evals.due())
        (self.d / "profile" / "profile.md").write_text("Made-up candidate, with a new line")
        self.assertEqual(evals.due(), "profile")
        self.check()
        with mock.patch.object(evals, "load_config", lambda: {"model_scoring": "another"}):
            self.assertEqual(evals.due(), "model")
        with mock.patch.object(triage, "PROMPT", "A new prompt {{PROFILE}} {{JOBS}}"):
            self.assertEqual(evals.due(), "prompt")

    def test_due_after_new_marks_and_after_a_month(self):
        evals.top_up()
        self.mark_all(at=days_ago(40))
        self.check()
        was = evals.last()
        evals.write(sorted(evals.RUNS.glob("*.json"))[-1], {**was, "at": days_ago(evals.CHECK_DAYS + 1)})
        self.assertEqual(evals.due(), "month")
        evals.write(sorted(evals.RUNS.glob("*.json"))[-1], {**was, "at": days_ago(2)})
        self.assertIsNone(evals.due())
        evals.write(evals.LABELS, {**evals.marks(), "r1": {"mark": "no", "at": days_ago(1)}})
        self.assertEqual(evals.due(), "marks")


if __name__ == "__main__":
    unittest.main()
