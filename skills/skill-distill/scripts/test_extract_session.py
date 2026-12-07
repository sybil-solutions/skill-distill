#!/usr/bin/env python3
"""Regression tests for the Claude transcript parser, including subagent (sidechain) handling.

Run: python3 .agents/skills/skill-distill/scripts/test_extract_session.py
(stdlib unittest only: this skill is vendored and must not add dependencies)
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

import extract_session as es


def write_jsonl(path, rows):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return Path(path)


def user_row(text, sidechain=True, agent="a1", session="sess-1", meta=False):
    row = {"type": "user", "isSidechain": sidechain, "sessionId": session, "agentId": agent,
           "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
    if meta:
        row["isMeta"] = True
    return row


def assistant_text(text, sidechain=True, agent="a1", session="sess-1"):
    return {"type": "assistant", "isSidechain": sidechain, "sessionId": session, "agentId": agent,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def assistant_tool(name, args, sidechain=True, agent="a1", session="sess-1"):
    return {"type": "assistant", "isSidechain": sidechain, "sessionId": session, "agentId": agent,
            "message": {"role": "assistant", "content": [{"type": "tool_use", "name": name, "input": args}]}}


def tool_result(text, sidechain=True, agent="a1", session="sess-1"):
    return {"type": "user", "isSidechain": sidechain, "sessionId": session, "agentId": agent,
            "message": {"role": "user", "content": [{"type": "tool_result", "content": text}]}}


class SidechainParsing(unittest.TestCase):
    def test_sidechain_rows_are_parsed_not_skipped(self):
        rows = [user_row("do the thing"), assistant_text("done")]
        events = list(es.parse_claude(rows))
        kinds = [e[0] for e in events]
        self.assertIn("user", kinds)
        self.assertIn("assistant", kinds)
        self.assertEqual(kinds.count("agent"), 1)

    def test_agent_event_carries_parent_session(self):
        rows = [user_row("x", session="parent-42", agent="abc")]
        meta = [e[1] for e in es.parse_claude(rows) if e[0] == "agent"][0]
        self.assertEqual(meta["parent_session"], "parent-42")
        self.assertEqual(meta["agent_id"], "abc")

    def test_meta_rows_are_dropped(self):
        rows = [user_row("injected", meta=True), user_row("real")]
        texts = [e[1] for e in es.parse_claude(rows) if e[0] == "user"]
        self.assertEqual(texts, ["real"])


class HandbackSelection(unittest.TestCase):
    """Finding: the handback must win over earlier assistant progress text."""

    def test_handback_beats_progress_text(self):
        rows = [
            user_row("review this"),
            assistant_text("Starting the review now."),
            assistant_tool("Read", {"file_path": "/tmp/a.py"}),
            tool_result("contents"),
            assistant_text("Halfway through, still checking."),
            assistant_tool("SubagentHandback", {"message": "## Verdict\n\nshipped"}),
            tool_result('{"success":true}'),
        ]
        d = write_jsonl(Path(tempfile.mkdtemp()) / "subagents" / "agent-a1.jsonl", rows)
        summary = es.summarize(d, "claude")
        self.assertTrue(summary["is_subagent"])
        self.assertIn("Verdict", summary["final"])
        self.assertNotIn("Halfway", summary["final"])

    def test_assistant_final_used_when_no_handback(self):
        rows = [user_row("x"), assistant_text("earlier"), assistant_text("the answer")]
        d = write_jsonl(Path(tempfile.mkdtemp()) / "sess.jsonl", rows)
        self.assertEqual(es.summarize(d, "claude")["final"], "the answer")


class SubagentDiscovery(unittest.TestCase):
    """Findings: relative-path self-exclusion, and unreadable transcripts must be reported."""

    def _session(self):
        root = Path(tempfile.mkdtemp())
        main = write_jsonl(root / "proj" / "sess-1.jsonl", [user_row("task", sidechain=False), assistant_text("ok", sidechain=False)])
        write_jsonl(root / "proj" / "sess-1" / "subagents" / "agent-a1.jsonl",
                    [user_row("child task"), assistant_tool("Bash", {"command": "ls"}),
                     assistant_tool("SubagentHandback", {"message": "child report"})])
        write_jsonl(root / "proj" / "sess-1" / "subagents" / "agent-a2.jsonl",
                    [user_row("second child"), assistant_tool("Read", {"file_path": "/x"})])
        return main

    def test_include_subagents_lists_children(self):
        main = self._session()
        summary = es.summarize(main, "claude", include_subagents=True)
        self.assertEqual(len(summary["subagents"]), 2)
        self.assertNotIn("subagent_errors", summary)

    def test_rendered_markdown_carries_the_subagents_block(self):
        """reference.md is what the teacher reads, so assert the rendered block, not just the JSON."""
        main = self._session()
        md = es.to_markdown(es.summarize(main, "claude", include_subagents=True))
        self.assertIn("## Subagents (2)", md)
        self.assertIn("child report", md)
        self.assertRegex(md, r"### `a1` — \d+ tool calls")

    def test_main_session_keeps_its_own_final_answer(self):
        """A session that embeds sidechain rows is still a session: no handback override, no subagent header,
        and the child's turns, tool calls and steps are not counted as the session's own work."""
        root = Path(tempfile.mkdtemp())
        main = write_jsonl(root / "proj" / "sess-2.jsonl", [
            user_row("parent task", sidechain=False),
            assistant_text("my own answer", sidechain=False),
            user_row("child task", agent="kid"),
            assistant_tool("SubagentHandback", {"message": "the child report"}, agent="kid"),
            assistant_text("child progress", agent="kid"),
        ])
        summary = es.summarize(main, "claude")
        self.assertFalse(summary["is_subagent"])
        self.assertEqual(summary["final"], "my own answer")
        self.assertEqual(summary["user_turns"], 1)
        self.assertEqual(summary["tool_calls"], 0)
        self.assertEqual([a["agent_id"] for a in summary["agents"]], ["kid"], "lineage is still reported")
        md = es.to_markdown(summary)
        self.assertNotIn("· parent session", md)
        self.assertNotIn("SubagentHandback", md)
        self.assertNotIn("child progress", md)

    def test_relative_input_does_not_list_itself(self):
        main = self._session()
        child = main.parent / "sess-1" / "subagents" / "agent-a1.jsonl"
        rel = "./" + os.path.relpath(child)  # pathlib drops the leading ./ that the caller passed
        summary = es.summarize(rel, "claude", include_subagents=True)
        listed = [s["source"] for s in summary["subagents"]]
        self.assertNotIn(str(child.resolve()), [str(Path(p).resolve()) for p in listed])
        self.assertEqual(len(listed), 1)

    def test_subagent_file_does_not_include_itself(self):
        main = self._session()
        child = main.parent / "sess-1" / "subagents" / "agent-a1.jsonl"
        summary = es.summarize(child, "claude", include_subagents=True)
        listed = [s["source"] for s in summary["subagents"]]
        self.assertNotIn(str(child.resolve()), listed)
        self.assertEqual(len(listed), 1)

    def test_unreadable_transcript_is_reported_not_swallowed(self):
        main = self._session()
        # Deterministic failure that does not depend on permissions: glob matches the directory, opening it
        # raises IsADirectoryError. A chmod gate would skip under root and leave the branch uncovered.
        broken = main.parent / "sess-1" / "subagents" / "agent-a3.jsonl"
        broken.mkdir()
        summary = es.summarize(main, "claude", include_subagents=True)
        self.assertEqual(len(summary["subagents"]), 2)
        self.assertEqual(len(summary["subagent_errors"]), 1)
        self.assertIn("agent-a3.jsonl", summary["subagent_errors"][0]["source"])
        md = es.to_markdown(summary)
        self.assertIn("subagent transcript skipped", md)


if __name__ == "__main__":
    unittest.main(verbosity=2)
