---
title: Each agent gets a role file, a one-line prompt and one brief call, and reports in key=value lines
status: accepted
date: 2026-11-23
areas: [sdd/orchestrate]
supersedes: []
amends: []
---

# Each agent gets a role file, a one-line prompt and one brief call, and reports in key=value lines

## Intent

Keep each agent's context to what its step needs, and keep what it sends back small enough that whoever reads it doesn't grow with the work.

## Context

From a day-long orchestrated run (2026-11-22):

- Every reviewer returned its whole review although the doc asked for a summary, and every worker a multi-page report; the orchestrator's own prompts widened the ask, then re-typed the findings into the fix prompts.
- Each prompt was written by hand and repeated rules the docs already held, and each sub-agent then spent its first turns loading docs piece by piece, a fix worker or re-reviewer the full docs for a round that needed a part of them.

## Decision

- Each role (worker, review, re-review, fix) has a role file saying what it reads and its rules. `dispatch.md` holds the one-line prompt each role gets.
- One `sdd brief` call (`--fix`, `--review`) gives an agent the round's context: the task, what it links, the checks, the dependents.
- An agent's report is a fixed set of `key=value` lines defined in its role file; the prompt doesn't restate it.

## Alternatives considered

- **Prompts written per dispatch** (what it was). Long, inconsistent, and each one restated rules the agent then loaded again.
- **Full reports read by the orchestrator.** Every report became part of a context that only needed its outcome.

## Consequences

- Changing what a role does means changing its role file, which every later dispatch reads.
- With the deterministic driver (`2026-11-28-a-deterministic-driver-runs-orchestration`), the `key=value` lines are parsed by code, so their format is a contract.
