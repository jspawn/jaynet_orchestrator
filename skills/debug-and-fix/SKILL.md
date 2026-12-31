---
name: debug-and-fix
shape: debug-and-fix
checkpoints:
  - Failure reproduced, actual error captured (note.set)
  - Root cause located, not just the crashing line
  - Exactly one fix applied, re-run after the change
  - The EXACT failing command from step 1 re-ran green
  - Surrounding suite / neighbors of the change still pass
description: >
  Reproduce, diagnose, and fix bugs, failing tests, broken builds, or
  performance regressions — tight feedback loop, root cause, single fix,
  regression test.
---
# Debug and fix — the procedure

Never fix against a description of a bug instead of the actual failure, and
never stop at "looks right". Run the steps in order. The failing check is the
spec — never weaken it to pass.

## 1. Build a tight feedback loop & reproduce first
Before changing anything, get ONE fast, deterministic, red-capable command
that reproduces the exact symptom and capture the actual error verbatim in
`note.set`.

Ways to build the repro loop (roughly in order):
1. **Failing test** at the seam that reaches the bug (`code.run` / `code.check` / `test.run`).
2. **curl / HTTP script** or **CLI invocation** with a fixture input diffed against known-good.
3. **Headless browser** (`browser.*`) asserting on DOM/console.
4. **Trace replay** (`trace.query view=events run_id=...`) — replay real failing payloads in isolation.
5. **Property / fuzz / bisection harness** (`git bisect run`) for flaky or regression bugs.

Shrink the repro (cut inputs/steps one at a time) until every remaining element
is load-bearing. For **performance regressions**, measure a baseline first
(timing harness / profiler / query plan) before changing code.

## 2. Locate the root cause, not the symptom
- Read the error site, then trace UP: who calls this with what? The crashing
  line is rarely the bug's line.
- For non-obvious bugs, list **2–4 falsifiable hypotheses** ("if X is the
  cause, probe Y will show Z") before editing.
- Probe one variable at a time (REPL/one-line check or targeted log tagged
  `[DEBUG-xxxx]` so cleanup is one grep).
- Beyond a small edit → `specialist.delegate` with the reproduction command
  and captured error, not a half-formed theory.

## 3. Fix ONE thing (+ regression test)
- Where a good seam exists, turn the minimal repro into a failing regression
  test first, then apply the smallest change that fixes the root cause.
- Re-run after every change — never stack two untested fixes. Same failure
  twice → hypothesis is wrong; go back to step 2 with the new evidence.

## 4. Verify — exact check, neighborhood, cleanup
- Re-run the EXACT failing command from step 1 (green is the bar).
- Run the surrounding test suite / callers of what you touched.
- Remove all `[DEBUG-...]` logs and throwaway harnesses.
- If the check contradicts the spec, STOP and name the contradiction — never
  edit a test to hide a bug unless the user explicitly rules the test wrong.

## 5. Escalation rungs (when stuck, in order)
1. Re-read the full error — the clue you skipped is usually in the middle.
2. `web.search` the exact error message with library + version.
3. `specialist.delegate` the stuck unit with reproduction + notes.
4. Still blocked → report what you ruled out and ask.

## Anti-patterns
- Editing code before running the failing check.
- Claiming "fixed" without re-running, or weakening/deleting the failing test.
- Patching the crashing line while the bad value originates three callers up.
- Tweaking the same failed fix twice instead of changing hypothesis.
