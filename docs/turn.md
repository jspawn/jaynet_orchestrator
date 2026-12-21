# Life of a turn

*Contributor doc — the exact execution order of one agent-loop iteration and
where each rail sits in it. Grounded in `runtime/loop.py` (`AgentRuntime.run`),
the dispatch pipeline (`runtime/dispatch_guards.py`), run-settings parsing
(`runtime/run_setup.py`) and the guard registries (`runtime/turn_guards.py`,
`runtime/final_guards.py`). The per-rail table with config keys and live-case
origins is [rails.md](rails.md) (generated).*

One `run()` iteration is: budget tick → watched-job completion notices →
compaction pass → **pre-turn guards** → **model
turn** → either the **final-answer path** (no tool calls) or the **tool
path**. The tool path resolves every call through the **tool-call gates**
(the pre-exec `DISPATCH_GATES` pipeline in `runtime/dispatch_guards.py`),
executes the survivors, then fires the **post-tool guards** over the
results. The final-answer path iterates the **final-answer guards**,
applies the **bounce cap**, and last runs the **verifier** (only for runs
with a `verify=` check).

```mermaid
flowchart TB
    START(["turn start — budget.tick + watched-job notices + compaction pass"]) --> PRE["PRE-TURN GUARDS<br/>budget_warning → budget_final_notice →<br/>context_warning → stall_check →<br/>deliverable_warn → wrap_up → diagnosing_skill → task_state"]
    PRE --> MT["MODEL TURN<br/>persisted budget/compaction notes +<br/>ephemeral turn anchor; usage/cost accounted"]
    MT -->|"text, no tool calls"| FA["FINAL-ANSWER GUARDS<br/>cap → trunc → empty → markup →<br/>requirements → deliverable →<br/>verify_delegate → just_reply → procedure → assumption_check → output_validation"]
    FA -->|"a guard nudges"| BC{"bounce cap<br/>agent.max_bounces_per_answer<br/>default 3"}
    BC -->|"under cap: nudge appended"| MT
    BC -->|"at cap: accept, bounce_cap event"| VER
    FA -->|"no guard fires"| VER["VERIFIER — verify= runs only<br/>sandboxed check + tamper compare,<br/>max_checks + stall_after bounds"]
    VER -->|"pass / no verify"| DONE(["run ends"])
    VER -->|"fail: report fed back"| MT
    MT -->|"tool calls"| GATES["TOOL-CALL GATES — DISPATCH_GATES, sequential<br/>malformed → admin-only → allowlist →<br/>phantom_tool → stall hard-stop →<br/>repeat-error block → j-space badge → strength →<br/>dispatch → delegate-enforce → JSON parse →<br/>fresh-retry → strength_assist → duplicate →<br/>near-duplicate → privacy → confirmation"]
    GATES -->|"rejected: error result,<br/>never executed"| POST
    GATES --> EXEC["EXECUTE<br/>parallel (parallel_tools.enabled, default on)<br/>serialized on GPU-exclusive tools"]
    EXEC --> POST["POST-TOOL GUARDS<br/>failure_streak → host_give_up →<br/>verify_arm → research_synthesis →<br/>delegate_nudge → badge_watch<br/>(hints reassemble fail → research → delegate → badge → host)"]
    POST -->|"results + hints appended"| MT
```

Notes that don't fit the diagram:

- A leading request such as `Use specialist.delegate exactly once` or
  `Call web.fetch first` narrows the root model’s first turn to the named
  tool if it is already available. All normal dispatch checks still apply.
- The `duplicate` guard checks specialist calls again at execution time so it
  can see a successful sibling in the same batch. It remembers the last
  answer-only delegation across checklist notes and read-only queries.
  A revised brief, a failed review, a workspace change, or a checklist that
  runs verification permits another attempt. Explicit requests for multiple
  samples can repeat. With an explicit single delegation, success removes
  both delegate aliases for the rest of the run.

- **Registry order is load-bearing** in all four registries — it is
  the historical order of the inline blocks, kept so traces, hint
  concatenation and the UI are unchanged. Append new guards; never reorder
  silently (the module docstrings say the same).
- The pre-turn `diagnosing_skill` guard loads `diagnosing-bugs` once after the
  configured same-failure streak. It adds instructions and `skill_autoload`
  telemetry only; it never runs a diagnostic tool itself.
- Every guard application also emits one uniform `guard_fired` event
  (`{"name", "phase", "turn"}`) in addition to its legacy events — the
  rails' fire-rate telemetry. Dispatch-gate rejections emit it too
  (`phase: "dispatch"`).
- The **tool-call gates** are registered in the `DISPATCH_GATES` pipeline
  (`runtime/dispatch_guards.py`), where each gate carries an `ablatable` flag
  and per-call `continue` rejection semantics (exact historical order kept).
  Legal `guards_off` names across all four registries are derived by
  `eval_runner.known_guard_names()` (and listed in [rails.md](rails.md)).
- The **bounce cap counts per answer, not per run**: a turn with tool calls
  resets the counter (`rs.answer_bounces = 0` before the gates).
- The **verifier** is deliberately not a guard: it is a bounded retry loop
  (`agent.verify.max_checks`, `stall_after`) with its own tamper comparison
  and break semantics, so it stays inline. A failed run check overrides
  earlier specialist successes until the run check passes. On exhaustion
  the final answer contains the failure report without the rejected draft.
  Runs with an active verifier stream progress and publish the answer in
  `run_finish` to prevent a rejected draft reaching clients as live tokens.
- The wrap-up endgame (tools OFF for the rest of the run) is announced by
  the pre-turn `wrap_up` guard; a model that still emits tool calls on the
  wrap-up turn is cut, not re-gated.
- **GPU-exclusive serialization:** With `parallel_tools.enabled` on (default),
  independent approved tool calls run concurrently — except any turn containing
  a GPU-exclusive tool (`Tool.gpu_exclusive = True`, e.g. `specialist.delegate`,
  `model.use`, `model.measure`, `serve.start`/`stop`, `image.generate`,
  `audio.speak`/`clone`), which automatically executes sequentially.
- **Privacy & confirmation dispatch gates:** `privacy` covers cloud LLM calls,
  `web.*`, `browser.*`, `arxiv.*`, `user_mcp.*`, connectors, and `llm.call`
  workspace image reads; `confirmation` checks `runtime/confirm_policy.py`
  (`confirmation.auto_approve_workspace_edits` and sandboxed `code.run`-only
  `confirmation.allow_command_prefixes`) before prompting, without ever
  bypassing `privacy` or cloud gates.
- Under `tools.code.brain_mode: dispatch` the model turn runs on the lean
  dispatch prompt (`orchestrator.dispatch_prompt`, shipped
  `prompts/orchestrator-dispatch.md`) instead of the gate prompt — the pick
  happens per run in `_system_prompt` with the same predicate as the
  `dispatch` tool-call gate, which rejects the brain's source-file writes
  from the first call.

## Task state and output checks

The top-level agent keeps a `TaskState` in memory for each run. Ordinary chat
and child runs skip it. Neither feature changes tool permissions or adds an
LLM call to successful short runs.

### Output rules

With `agent.output_spec_gate` and `agent.output_validation` enabled, the runtime
keeps explicit output constraints separately from editable todos. It checks
direct instructions for JSON syntax, spelling numbers out, decimal places,
hex width, length, item count and ordering. An explicit request for the
answer alone also checks the raw reply for labels, Markdown wrappers and
extra prose. A request for two named fields separated by a comma checks
both fields are present. Otherwise a separate `FINAL ANSWER` line can
scope validation to the value and explanations may still contain figures. Scale requests remain reminders because a bare
number gives no reliable evidence of its units.

A violation can request one correction per run within the existing bounce
budget. If the returned answer still fails at normal completion, the runtime
keeps the answer, sets status to `unverified`, and reports the reason.
The `output_validation` event carries `issue` and `retry`. Existing tool
verification results remain separate. This check cannot establish factual
correctness or determine whether a title is complete. An automatic architect
response bypasses the parent correction loop and its terminal format check.

### Progress snapshots

With `agent.task_state` enabled, the runtime compares search result URLs,
fetched content, HTTP response bodies and successful `code.check` output.
Each tool batch contributes at most one observation. It remembers up to 256
fingerprints. Changed arguments alone do not count as new evidence. A new
result can still be irrelevant. Repeated evidence across consecutive
batches can advance the stall ladder even if tool arguments change.

With stall checks enabled, 3, 5 and 8 evidence turns without new results
prompt the model to identify a gap, change its approach, then synthesize
what it can support. New evidence or successful work such as a file edit
resets the streak. When no strategy advice has fired, the second stall
warning can suggest an independent method even if fresh observations
broke the streak. The `strategy` flag on `stall_check` records this.

After three diagnostic turns on tasks with explicit minimum or exact
quantities, the agent is asked to test a boundary example against the
original rules. Diagnostic turns six and twelve can prompt an independent
check even with fresh results. These reminders do not force a stop.
After a successful `code.check`, the separate `assumption_check` final
guard can ask once for a recheck if the answer describes the same number
and unit as a maximum. This heuristic cannot establish correctness.
Use `guards_off` to disable the final recheck independently.

After eight more evidence turns, or after compaction with new observations,
a short snapshot restores turn references, progress counts, outstanding
todo IDs and applicable output constraints. The same snapshot accompanies
a repeated-evidence reminder. At most eight snapshots are appended per run.
The runtime never copies raw tool content into these system notes. A
`task_state` event records observed and stagnant turn counts and whether a
stagnation reminder or compaction triggered the snapshot.

Both guards default on. For paired evals, disable `task_state` or
`output_validation` independently via `guards_off`. Compare corrected answers
and false positives alongside tool counts, tokens and wall time per case.
