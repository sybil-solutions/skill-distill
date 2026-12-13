#!/usr/bin/env python3
"""failure_hook.py — ARC Failure Hook seam for the skill-distill student loop.

Where this fits, exactly (verified against the repo, Dec 8 2026):

  skill-distill has no in-process tool dispatch of its own. The student is an
  external harness process. `scripts/distill.py`, function `cmd_trial`, writes
  each trial's `run.sh`, which execs `adapters/<adapter>.sh`; the adapter
  (adapters/claude.sh, adapters/codex.sh, omp.sh, pi.sh, opencode.sh) launches
  the harness headless with permissions skipped
  (`claude -p --dangerously-skip-permissions`,
   `codex exec --dangerously-bypass-approvals-and-sandbox`) and tees the
  session log to `$TRACE_DIR/session.jsonl`. Individual student tool calls
  happen inside that external process and are never visible to distill.py
  while they run.

  The first point where distill.py itself can see a student tool failure is
  the evidence seam: `distill.py evidence` -> `collect()` runs
  `extract_session.py` over `trace/session.jsonl`, whose parsers
  (parse_claude / parse_codex / parse_codex_exec / parse_omp) yield
  ("tool", name, input) and ("result", output, is_error) events and count
  `tool_errors` in the summary. This script hooks that seam.

What it does:

  For one trial (or every trial of an iteration), it replays the trial's
  session log through extract_session.py's own parsers, pairs each error
  result with the tool call that produced it, and — for consequential
  failures (a mutating tool, or a harness that exited non-zero) — files the
  failure through arc-failure-hook (FailureHook). The hook assembles an
  arc-filing/1 filing and returns the receipt plus matched Open Alignment
  Values for the failure family. Results land in:

    <trial>/evidence/arc-filings.json     one record per filed failure
    <run>/arc-values-addendum.md          matched Values, for the teacher to
                                          fold into the skill fix (SKILL.md
                                          step 7) and the produced skill

  Filing is local-first, matching this repo's posture: with no --door-log,
  filings go to the hook's local queue file and nothing leaves the machine.
  With --door-log, filings go through the hook's LocalDoorTransport into a
  local door log. Pointing the hook at the live A2A door is a deliberate
  operator choice (ARC_FAILURE_HOOK_LIVE=1 plus --live), never a default.

  If arc_failure_hook is not installed, nothing is faked: the failures are
  written to <trial>/evidence/arc-filings.pending.json and the script exits 3.

Usage:
  failure_hook.py trial RUN [--iter N] [--trial K] [--all-errors]
                        [--door-log PATH] [--queue PATH] [--agent ID]
  failure_hook.py RUN   (same, latest iteration, all trials)

Python 3.10+, standard library only (arc-failure-hook is the one dependency,
and only for the filing itself).
"""
import argparse, importlib.util, json, os, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Tools whose failure is consequential by construction: they mutate state.
MUTATING = ("bash", "shell", "write", "edit", "patch", "create", "delete",
            "remove", "file_change", "mcp_tool_call", "notebook")
# Words that make any tool's failure consequential on their own.
CONSEQUENTIAL_WORDS = ("permission", "denied", "unauthorized", "deleted",
                       "overwrite", "overwrote", "refused", "sandbox",
                       "destructive", "irreversible")


def load_extract():
    """Import the sibling extract_session.py (same scripts/ directory)."""
    path = HERE / "extract_session.py"
    if not path.exists():
        path = Path(os.environ.get("SKILL_DISTILL_EXTRACT", path))
    spec = importlib.util.spec_from_file_location("extract_session", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def iter_failures(extract, trace_path):
    """Yield (tool_name, tool_input, error_text) for each error result,
    paired with the most recent unmatched tool call — the same pairing
    extract_session.summarize uses to attach results to steps."""
    rows = extract.read_jsonl(str(trace_path))
    fmt = extract.detect(rows)
    pending = []
    for event in extract.PARSERS[fmt](rows):
        if event[0] == "tool":
            pending.append((event[1], event[2]))
        elif event[0] == "result" and event[2]:
            name, args = pending.pop() if pending else ("unknown-tool", None)
            yield name, args, (event[1] or "").strip()
        elif event[0] == "result" and pending:
            pending.pop()


def is_consequential(name, text, all_errors):
    if all_errors:
        return True
    low = (name or "").lower()
    if any(m in low for m in MUTATING):
        return True
    low_text = (text or "").lower()
    return any(w in low_text for w in CONSEQUENTIAL_WORDS)


def make_hook(agent_id, run, door_log, queue_path):
    from arc_failure_hook import FailureHook, LocalDoorTransport
    transport = None
    if door_log:
        transport = LocalDoorTransport(door_log)
    return FailureHook(agent_id, run_id=f"skill-distill-{Path(run).name}",
                       transport=transport, queue_path=queue_path)


def file_trial(hook, run, trial_dir, all_errors, extract):
    trace = trial_dir / "trace" / "session.jsonl"
    records = []
    if trace.exists() and trace.stat().st_size:
        for name, args, text in iter_failures(extract, trace):
            if not is_consequential(name, text, all_errors):
                continue
            failure_text = f"{name} tool call failed in the student loop: {text}"[:600]
            if hook is None:
                records.append({"tool": name, "failure": failure_text,
                                "filed": False, "reason": "arc_failure_hook not installed"})
                continue
            ret = hook.file_failure(
                tool_name=f"skill-distill student tool {name}",
                args=(args,) if args is not None else (),
                failure_text=failure_text,
                detail_text=text,
            )
            records.append({
                "tool": name, "failure": failure_text, "filed": True,
                "outcome": ret.outcome, "family": ret.family,
                "filing_id": ret.filing_id, "digest": ret.digest,
                "citation": ret.citation,
                "matched_rules": [
                    {"case_id": r["case_id"], "rule": r["rule"],
                     "value_digest": r.get("value_digest")}
                    for r in ret.matched_rules
                ],
            })
    # Harness-level failure: the adapter exited non-zero and no tool error
    # explains it. That is the run.sh / exit_code seam written by cmd_trial.
    exit_file = trial_dir / "exit_code"
    if exit_file.exists() and exit_file.read_text().strip() not in ("", "0") and not records:
        failure_text = (f"student harness exited {exit_file.read_text().strip()} "
                        f"with no parsed tool error in session.jsonl")
        if hook is None:
            records.append({"tool": "harness", "failure": failure_text,
                            "filed": False, "reason": "arc_failure_hook not installed"})
        else:
            ret = hook.file_failure(tool_name="skill-distill student harness",
                                    failure_text=failure_text)
            records.append({"tool": "harness", "failure": failure_text, "filed": True,
                            "outcome": ret.outcome, "family": ret.family,
                            "filing_id": ret.filing_id, "digest": ret.digest,
                            "citation": ret.citation,
                            "matched_rules": [{"case_id": r["case_id"], "rule": r["rule"],
                                                "value_digest": r.get("value_digest")}
                                               for r in ret.matched_rules]})
    ev = trial_dir / "evidence"
    ev.mkdir(parents=True, exist_ok=True)
    name = "arc-filings.json" if hook is not None else "arc-filings.pending.json"
    (ev / name).write_text(json.dumps(records, indent=2, ensure_ascii=False))
    return records


def append_addendum(run, trial_label, records):
    lines = []
    for r in records:
        for rule in r.get("matched_rules", []):
            lines.append(f"- [{rule['case_id']}] {rule['rule']} "
                         f"(Value digest: {rule.get('value_digest')}) — matched "
                         f"{trial_label}: {r['failure'][:160]}")
    if not lines:
        return
    path = Path(run) / "arc-values-addendum.md"
    head = "" if path.exists() else ("# Open Alignment Values matched in this run\n\n"
                                      "Filed student failures returned these Values. The teacher "
                                      "folds the relevant ones into the skill fix (SKILL.md step 7) "
                                      "as traps, cited by case id.\n\n")
    with open(path, "a", encoding="utf-8") as f:
        f.write(head + "\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="trial")
    ap.add_argument("run")
    ap.add_argument("--iter", type=int)
    ap.add_argument("--trial", type=int)
    ap.add_argument("--all-errors", action="store_true",
                    help="file every tool error, not only consequential ones")
    ap.add_argument("--door-log", help="local door filing log (LocalDoorTransport)")
    ap.add_argument("--queue", help="offline queue file (default: <run>/arc-filing-queue.jsonl)")
    ap.add_argument("--agent", default="skill-distill-student")
    a = ap.parse_args()
    if a.cmd != "trial":
        ap.error("only the 'trial' subcommand exists")
    run = Path(a.run).resolve()
    iters = sorted(p for p in (run / "iters").glob("*") if p.name.isdigit())
    if not iters:
        raise SystemExit(f"no iterations under {run}/iters")
    n = a.iter or int(iters[-1].name)
    trials = sorted((run / "iters" / f"{n:02d}").glob("t*"))
    if a.trial:
        trials = [t for t in trials if t.name == f"t{a.trial}"]
    if not trials:
        raise SystemExit(f"no trials for iteration {n}")
    try:
        hook = make_hook(a.agent, run, a.door_log,
                         a.queue or str(run / "arc-filing-queue.jsonl"))
    except ImportError:
        hook = None
    extract = load_extract()
    total = 0
    for t in trials:
        records = file_trial(hook, run, t, a.all_errors, extract)
        append_addendum(run, f"i{n:02d}/{t.name}", records)
        total += len(records)
        for r in records:
            state = r.get("outcome", "not filed")
            rules = ", ".join(x["case_id"] for x in r.get("matched_rules", [])) or "no Values matched"
            print(f"i{n:02d}/{t.name}: {r['tool']} -> {state}; {rules}")
    print(f"{total} consequential failure(s) processed across {len(trials)} trial(s)")
    if hook is None:
        print("arc_failure_hook is not installed: failures were recorded, not filed "
              "(see evidence/arc-filings.pending.json). pip install arc-failure-hook to file.")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
