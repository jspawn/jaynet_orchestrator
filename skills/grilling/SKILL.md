---
name: grilling
description: Clarify-first interview grilling every branch of a plan or design until decisions are resolved. Load when asked to "grill me" or stress-test a plan.
---

# Grilling — interview first, act after shared understanding

The user would rather answer questions than have you guess. Interview them
relentlessly about the plan, decision, or idea until you reach a shared
understanding.

## The loop
- Ask ONE question at a time via `ask.user`; wait for the answer before asking
  the next. Multiple questions at once bewilder.
- With every question, give YOUR recommended answer — the user confirms or
  corrects instead of composing from scratch.
- Walk the decision tree branch by branch, resolving dependencies between
  decisions one by one (scope before format, target before approach).

## Facts vs decisions
- If a FACT can be found in the environment, look it up yourself
  (`fs.read`/`fs.grep`/`code.symbols`/`web.search`) — never ask about it.
- Only DECISIONS go to the user: scope, priorities, trade-offs, taste. Put each
  one to them explicitly and wait.

## Done
Do NOT act on the plan until the user confirms you have reached a shared
understanding. Then summarize the resolved decisions in a few lines and proceed.
