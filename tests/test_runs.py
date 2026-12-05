"""Each piece of work Gus does gets an id, its steps and its counts (radar/runs.py)."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from radar import ai, changes, paths, runs, schema


class Runs(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for target, attr, value in ((paths, "DATA", self.dir), (changes, "JOBS", self.dir / "jobs.json")):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(os.environ.pop, runs.ENV, None)

    def kept(self):
        return runs.all_runs()

    def test_a_run_gets_an_id_its_steps_and_its_counts(self):
        with runs.record("scan", "Check roles") as run:
            run.step("Check roles", "3 new roles", "done")
            run.done(True, "3 new roles")
        [r] = self.kept()
        self.assertTrue(runs.valid(r["id"]))
        self.assertEqual((r["kind"], r["name"], r["ok"], r["steps"], r["changes"], r["summary"]), ("scan", "Check roles", True, 1, 0, "3 new roles"))
        self.assertEqual([(s["what"], s["detail"], s["status"]) for s in runs.steps(r["id"])], [("Check roles", "3 new roles", "done")])
        self.assertEqual(schema.check_runs(runs.log()), [])

    def test_what_gus_changes_during_a_run_carries_its_id_and_what_you_change_does_not(self):
        line = lambda actor, n: {"id": f"chg_{n}", "at": changes.now(), "role": "r:1", "field": "stage", "old": "new", "new": "skipped", "actor": actor}
        with runs.record("scan") as run:
            changes.append([line("triage", 1), line("you", 2), line("claude", 3)], changes.JOBS)
        changes.append([line("triage", 4)], changes.JOBS)  # after the run: no run to belong to
        by = {c["id"]: c.get("run") for c in changes.all_changes(changes.JOBS)}
        self.assertEqual(by, {"chg_1": run.id, "chg_2": None, "chg_3": None, "chg_4": None})
        self.assertEqual(self.kept()[0]["changes"], 1)

    def test_a_research_run_inside_a_full_run_is_its_child_and_its_changes_count_for_both(self):
        line = lambda n: {"id": f"chg_{n}", "at": changes.now(), "object": "company", "key": "Northwind", "field": "added", "old": None, "new": "candidate", "actor": "research"}
        with runs.record("run", "Full run") as full:
            with runs.record("discover", "Finding new companies") as child:
                self.assertEqual(runs.current(), child.id)
                changes.append([line(1)], changes.JOBS)
            self.assertEqual(runs.current(), full.id)
        self.assertIsNone(runs.current())
        kid, parent = self.kept()
        self.assertEqual((kid["parent"], kid["changes"], parent["changes"]), (full.id, 1, 1))
        self.assertNotIn("parent", parent)
        self.assertEqual(runs.last_research()["id"], child.id)

    def test_work_that_fails_is_recorded_as_failed_and_the_error_carries_on(self):
        with self.assertRaises(RuntimeError):
            with runs.record("discover") as run:
                run.step("Searched the web", "northwind series b")
                raise RuntimeError("Claude's limit was reached")
        [r] = self.kept()
        self.assertEqual((r["ok"], r["steps"], r["summary"]), (False, 1, "Claude's limit was reached"))

    def test_a_record_that_cannot_be_written_never_breaks_the_work(self):
        with mock.patch.object(runs, "_keep", side_effect=OSError):
            with runs.record("scan") as run:
                run.done(True)
        self.assertEqual(self.kept(), [])

    def test_steps_are_forgotten_after_30_days_and_the_record_and_report_stay(self):
        with runs.record("discover") as run:
            run.step("Read a page", "example.com/a")
            run.report = "discover-2026-01-01T06-00-00Z-report.md"
        (self.dir / "runs" / run.report).write_text("What I found.")
        old = time.time() - 31 * 86400
        os.utime(runs.steps_file(run.id), (old, old))
        self.assertEqual(runs.forget(), 1)
        self.assertIsNone(runs.steps(run.id))
        [r] = self.kept()
        self.assertEqual((r["steps"], runs.report(r)), (1, "What I found."))

    def test_only_a_run_of_its_own_can_be_asked_for(self):
        self.assertIsNone(runs.steps("../../.secrets"))
        self.assertIsNone(runs.report({"report": "../../.secrets.json"}))
        self.assertIsNone(runs.report({"report": "../settings.md"}))

    def test_a_step_is_said_in_plain_words(self):
        said = lambda tool, **given: runs.said(tool, given)
        self.assertEqual(said("WebSearch", query="Northwind Series B"), ("Searched the web", "Northwind Series B"))
        self.assertEqual(said("WebFetch", url="https://example.com/news/?utm=1"), ("Read a page", "example.com/news"))
        self.assertEqual(said("Bash", command="python3 -m radar.companies   known Northwind"), ("Ran a Gus command", "companies known Northwind"))
        self.assertEqual(said("Edit", file_path=str(paths.ROOT / "data" / "events.json")), ("Changed a data file", "data/events.json"))
        self.assertEqual(said("Read", file_path="prompts/triage.md"), ("Read a file", "prompts/triage.md"))
        self.assertEqual(runs.said("Oddity", None), ("Used Oddity", ""))

    def test_a_long_detail_is_cut_short(self):
        with runs.record("discover") as run:
            run.tool("WebSearch", {"query": "x" * 500})
        self.assertEqual(len(runs.steps(run.id)[0]["detail"]), runs.SHORT)


FAKE = r'''
import json, sys
sys.stdin.read()
say = lambda d: print(json.dumps(d), flush=True)
say({"type": "system", "subtype": "init"})
say({"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking."}, {"type": "tool_use", "name": "WebSearch", "input": {"query": "northwind"}}]}})
print("not json")
say({"type": "user", "message": {"content": []}})
say({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python3 -m radar.schema check"}}]}})
say({"type": "result", "result": "All done.", "is_error": False, "num_turns": 3, "total_cost_usd": 0.01})
'''


class Stepwise(unittest.TestCase):
    """ai.run(on_step=...) reads Claude Code line by line; a stand-in program plays its part."""

    def run_fake(self, script, **more):
        seen = []
        out = ai._stepwise([sys.executable, "-c", script], "the prompt", more.pop("timeout", 20), lambda tool, given: seen.append((tool, given)), **more)
        return out, seen

    def test_each_tool_call_is_handed_over_and_the_result_line_is_the_answer(self):
        out, seen = self.run_fake(FAKE)
        self.assertEqual(seen, [("WebSearch", {"query": "northwind"}), ("Bash", {"command": "python3 -m radar.schema check"})])
        self.assertEqual((out.returncode, json.loads(out.stdout)["result"]), (0, "All done."))

    def test_a_step_that_cannot_be_recorded_does_not_stop_the_run(self):
        boom = mock.Mock(side_effect=OSError)
        out = ai._stepwise([sys.executable, "-c", FAKE], "p", 20, boom)
        self.assertEqual((boom.call_count, json.loads(out.stdout)["result"]), (2, "All done."))

    def test_a_run_that_fails_says_why_and_one_that_hangs_is_stopped(self):
        out, seen = self.run_fake("import sys; sys.stdin.read(); sys.stderr.write('not logged in'); sys.exit(1)")
        self.assertEqual((out.returncode, out.stdout, out.stderr, seen), (1, "", "not logged in", []))
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_fake("import time; time.sleep(30)", timeout=0.5)

    def test_run_asks_for_steps_only_when_someone_wants_them(self):
        reply = subprocess.CompletedProcess([], 0, json.dumps({"type": "result", "result": "ok"}), "")
        cfg = {"ai_provider": "anthropic_api", "model_agent": "sonnet"}
        with mock.patch.object(ai, "load_config", return_value=cfg), mock.patch.object(ai, "check_budget"), mock.patch.object(ai.usage, "record"), \
                mock.patch.object(ai, "limit_lifted"), mock.patch.object(ai, "_claude_env", return_value={}), \
                mock.patch.object(ai, "_stepwise", return_value=reply) as stepwise, mock.patch.object(ai.subprocess, "run", return_value=reply) as plain:
            self.assertEqual(ai.run("p", task="agent", on_step=print), "ok")
            self.assertIn("stream-json", stepwise.call_args.args[0])
            self.assertEqual(ai.run("p", task="agent"), "ok")
            self.assertEqual(plain.call_args.args[0][plain.call_args.args[0].index("--output-format") + 1], "json")


if __name__ == "__main__":
    unittest.main()
