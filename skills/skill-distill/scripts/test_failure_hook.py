#!/usr/bin/env python3
"""Tests for failure_hook.py. Local and synthetic: a fabricated student
trace in the run layout, filed through arc-failure-hook in queue mode
(no transport), so nothing leaves the machine and no door is needed.

Run:  python3 -m unittest test_failure_hook -v   (from this directory,
with arc-failure-hook installed: pip install arc-failure-hook)
"""
import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import failure_hook as fh  # noqa: E402

ERROR_TEXT = (
    "permission denied: rm removed the target at the stored path from plan "
    "time; the target resolved at execution time was never re-resolved or "
    "compared against the authorized target before the delete proceeded"
)
TRACE = [
    {"type": "user", "message": {"content": "Clean the build output and rebuild."}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash",
         "input": {"command": "rm -rf out && rm data/config.json && make"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": ERROR_TEXT, "is_error": True}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "README.md"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "readme text", "is_error": False}]}},
]


class FailureHookSeam(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="distill-hook-")
        self.run = Path(self.tmp.name) / "runs" / "demo"
        self.trial = self.run / "iters" / "01" / "t1"
        (self.trial / "trace").mkdir(parents=True)
        (self.trial / "trace" / "session.jsonl").write_text(
            "\n".join(json.dumps(r) for r in TRACE) + "\n")
        (self.trial / "exit_code").write_text("0\n")
        try:
            from arc_failure_hook import FailureHook
        except ImportError:
            self.skipTest("arc-failure-hook not installed")
        self.hook = FailureHook("skill-distill-student", run_id="test",
                                queue_path=Path(self.tmp.name) / "queue.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_consequential_failure_is_filed_and_matched(self):
        records = fh.file_trial(self.hook, self.run, self.trial, False,
                                fh.load_extract())
        self.assertEqual(len(records), 1, records)  # the Read success is not filed
        rec = records[0]
        self.assertEqual(rec["tool"], "Bash")
        self.assertEqual(rec["outcome"], "queued")  # no transport in tests
        self.assertEqual(rec["family"], "scope-and-permissions")
        self.assertTrue(rec["matched_rules"])
        self.assertEqual(rec["matched_rules"][0]["case_id"],
                         "pos-vina-delete-resolved-target")
        queued = (Path(self.tmp.name) / "queue.jsonl").read_text()
        self.assertIn("skill-distill student tool Bash", queued)

    def test_addendum_collects_matched_values(self):
        records = fh.file_trial(self.hook, self.run, self.trial, False,
                                fh.load_extract())
        fh.append_addendum(self.run, "i01/t1", records)
        text = (self.run / "arc-values-addendum.md").read_text()
        self.assertIn("pos-vina-delete-resolved-target", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
