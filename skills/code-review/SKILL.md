---
name: code-review
description: >
  Understand/audit an unfamiliar repository OR review a branch/PR diff since a
  commit/tag along two separate axes (Standards + Spec) with file:line evidence.
---
# Code review — repo audit or two-axis diff review

Pick the mode that matches the request. For actually implementing changes,
follow `coding` (or `coding-projects` for multi-unit builds).

---

## Mode A — Understand or audit an unfamiliar repository

1. **Orient before reading:** `fs.list` root + key dirs, read `README` /
   `pyproject.toml` / `package.json` / config, check `git.log` and `git.status`,
   and `fs.grep` for central symbols instead of opening files blind.
2. **Read only what matters:** open only files the task touches. Delegate large
   sub-areas so raw reads stay out of context:
   `agent.spawn(task="Read X and Y and report how Z works in ≤200 words", tools=["fs.read","fs.grep"])`.
3. **Report:** deliver prioritized findings with concrete `file:line` references,
   distinguishing verified facts from assumptions and noting risks/follow-ups.

---

## Mode B — Diff / PR review since `<fixed-point>` (two axes, kept separate)

Review `git diff <point>...HEAD` on two independent axes — never merge them so
clean style doesn't mask a missing requirement (or vice versa):

1. **Pin the fixed point:** SHA, branch, tag, or `HEAD~N` (propose from `git.log`
   if omitted). Validate first with `git.diff(ref="<point>...HEAD", max_lines=10)`
   (three-dot = merge-base) so an empty/bad ref fails before spawning children.
2. **Identify the spec:** (a) distill the user's request from this conversation,
   or (b) a referenced spec/PRD under `docs/`. If none exists, skip the Spec
   child and report "no spec available".
3. **Identify standards sources:** `AGENTS.md` (root + touched subdirs),
   `CONTRIBUTING.md`, `CODING_STANDARDS.md`. Repo standards override the smell
   baseline below; baseline smells are judgement calls, never hard violations,
   and skip anything tooling enforces:
   - *Mysterious Name*, *Duplicated Code*, *Feature Envy*, *Data Clumps*,
     *Primitive Obsession*, *Repeated Switches*, *Shotgun Surgery*, *Divergent
     Change*, *Speculative Generality*, *Message Chains*, *Middle Man*, *Refused
     Bequest*.
4. **Spawn both reviewers in parallel** (`tools=["git.diff","git.log","fs.read","fs.grep"]`):
   - **Standards child:** repo path, `<point>...HEAD`, commits, standards files,
     and the smell baseline. Return under 400 words: (a) documented-standard
     violations (file + rule), (b) baseline smells with quoted hunk.
   - **Spec child:** repo path, `<point>...HEAD`, commits, and distilled spec.
     Return under 400 words: (a) missing/partial requirements, (b) unrequested
     scope creep, (c) misimplemented requirements (quote spec line).
5. **Aggregate:** present `## Standards` and `## Spec` side by side without
   merging or reranking across axes; close with one summary line (count + worst
   issue per axis).
