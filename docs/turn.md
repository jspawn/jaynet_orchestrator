# Life of a turn

*Contributor doc — the exact execution order of one agent-loop iteration and
where each rail sits in it. Grounded in `runtime/loop.py` (`AgentRuntime.run`),
the dispatch pipeline (`runtime/dispatch_guards.py`), run-settings parsing
(`runtime/run_setup.py`) and the guard registries (`runtime/turn_guards.py`,
`runtime/final_guards.py`). The per-rail table with config keys and live-case
origins is [rails.md](rails.md) (generated).*

One `run()` iteration is: compaction pass → **pre-turn guards** → **model
turn** → either the **final-answer path** (no tool calls) or the **tool
path**. The tool path resolves every call through the **tool-call gates**
(the pre-exec `DISPATCH_GATES` pipeline in `runtime/dispatch_guards.py`),
executes the survivors, then fires the **post-tool guards** over the
results. The final-answer path iterates the **final-answer guards**,
applies the **bounce cap**, and last runs the **verifier** (only for runs
with a `verify=` check).

```mermaid
flowchart TB
    START(["turn start — budget.tick + compaction pass"]) --> PRE["PRE-TURN GUARDS<br/>budget_warning → budget_final_notice →<br/>context_warning → stall_check →<br/>deliverable_warn → diagnosing_skill → wrap_up"]
    PRE --> MT["MODEL TURN<br/>persisted budget/compaction notes +<br/>ephemeral turn anchor; usage/cost accounted"]
    MT -->|"text, no tool calls"| FA["FINAL-ANSWER GUARDS<br/>cap → trunc → empty → markup →<br/>requirements → deliverable →<br/>verify_delegate → just_reply → procedure"]
    FA -->|"a guard nudges"| BC{"bounce cap<br/>agent.max_bounces_per_answer<br/>default 3"}
    BC -->|"under cap: nudge appended"| MT
    BC -->|"at cap: accept, bounce_cap event"| VER
    FA -->|"no guard fires"| VER["VERIFIER — verify= runs only<br/>sandboxed check + tamper compare,<br/>max_checks + stall_after bounds"]
    VER -->|"pass / no verify"| DONE(["run ends"])
    VER -->|"fail: report fed back"| MT
    MT -->|"tool calls"| GATES["TOOL-CALL GATES — DISPATCH_GATES, sequential<br/>malformed → admin-only → allowlist →<br/>phantom_tool → stall hard-stop →<br/>repeat-error block → j-space badge → strength →<br/>dispatch → delegate-enforce → JSON parse →<br/>fresh-retry → strength_assist → duplicate →<br/>near-duplicate → privacy → confirmation"]
    GATES -->|"rejected: error result,<br/>never executed"| POST
    GATES --> EXEC["EXECUTE<br/>sequential, or parallel opt-in<br/>(runtime.parallel_tools)"]
    EXEC --> POST["POST-TOOL GUARDS<br/>failure_streak → host_give_up →<br/>verify_arm → research_synthesis →<br/>delegate_nudge → badge_watch<br/>(hints reassemble fail → research → delegate → badge → host)"]
    POST -->|"results + hints appended"| MT
```

Notes that don't fit the diagram:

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
  and break semantics, so it stays inline.
- The wrap-up endgame (tools OFF for the rest of the run) is announced by
  the pre-turn `wrap_up` guard; a model that still emits tool calls on the
  wrap-up turn is cut, not re-gated.
- Under `tools.code.brain_mode: dispatch` the model turn runs on the lean
  dispatch prompt (`orchestrator.dispatch_prompt`, shipped
  `prompts/orchestrator-dispatch.md`) instead of the gate prompt — the pick
  happens per run in `_system_prompt` with the same predicate as the
  `dispatch` tool-call gate, which rejects the brain's source-file writes
  from the first call.
