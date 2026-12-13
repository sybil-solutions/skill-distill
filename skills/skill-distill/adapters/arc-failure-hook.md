# The adapter seam: where tool dispatch actually happens, per harness

skill-distill's adapters (`skills/skill-distill/adapters/*.sh`) are the only
code that starts the student. Each one launches an external harness process
headless, with permissions skipped, and tees its session log to
`$TRACE_DIR/session.jsonl`:

| adapter | launch line (as shipped) | log format `extract_session.py` parses |
|---|---|---|
| `claude.sh` | `claude -p --dangerously-skip-permissions --output-format stream-json --verbose` | `claude` (`parse_claude`: `tool_use` / `tool_result` with `is_error`) |
| `codex.sh` | `codex exec --json --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check --ignore-user-config --ignore-rules` | `codex-exec` (`parse_codex_exec`: `command_execution` with `exit_code`, `file_change` with `status == "failed"`) |
| `omp.sh`, `pi.sh`, `opencode.sh` | same shape: one headless session, log to `$TRACE_DIR/session.jsonl` | `omp` parser exists; opencode's JSON log has no parser yet (repo README) |

Consequences for placing the Failure Hook:

1. **There is no per-tool-call dispatch point inside skill-distill to wrap.**
   Tool calls are dispatched inside the Claude Code / Codex / omp process.
   Anyone claiming a "wrap the student's tool calls" integration at the
   distill.py level is wrapping something that does not exist there.
2. **Seam A — evidence time (implemented, `failure_hook.py`).**
   `distill.py evidence` → `collect()` already parses `session.jsonl` with
   `extract_session.py` and counts `tool_errors`. Replaying the same parsers
   and filing each consequential error through `FailureHook.file_failure`
   puts the filing at the first moment the loop itself can see the failure,
   with the tool name, its input (digest-pinned by the hook, never shipped
   raw), and the error text. Matched Values return into
   `arc-values-addendum.md`, where SKILL.md step 7 (fix the skill) consumes
   them as cited traps.
3. **Seam B — harness exit (implemented, same script).**
   `cmd_trial` writes each trial's `run.sh`, which records the adapter's
   exit code in `<trial>/exit_code`. A non-zero exit with no parsed tool
   error is a harness-level failure and is filed as one.
4. **Seam C — live dispatch, where dispatch is Python or MCP (reference
   implementation, `dispatch_wrap.py`).** If a future student harness is
   embedded in Python, or the student reaches tools through an MCP client,
   the live wrap exists: `StudentDispatch` here, and
   `arc_failure_hook.MCPFailureProxy` (wraps any `call_tool(name,
   arguments)` callable) in the hook package itself. This is the only
   shape that files *at the moment of failure* rather than at evidence
   time, and it is the shape to use if skill-distill ever grows an
   in-process student runner.
5. **What is deliberately not done:** patching the adapter shell scripts to
   intercept the harness's internal tool calls. The adapters' contract
   (adapters/README.md) is log-to-`session.jsonl`, stream stdout, exit with
   the harness's code; there is no tool-call callback in that contract, and
   screen-scraping the streamed stdout would file on presentation text
   rather than on the trace the repo itself treats as evidence.
