---
title: A deterministic driver runs orchestration; models run only for the work and for judgement
status: accepted
date: 2026-11-28
areas: [sdd/orchestrate]
supersedes: []
amends: []
---

# A deterministic driver runs orchestration; models run only for the work and for judgement

## Intent

Cut what an orchestrated run costs in tokens, and make its loop follow its rules every time. Models do what needs a model; the loop itself doesn't.

## Context

The orchestrator used to be a model session that read `orchestrating.md` and ran the loop itself. Measured runs:

- In the measured runs the orchestrator itself, not counting its sub-agents, took 512 to 1066 turns with an average context of 285K to 372K tokens, 190M to 300M cached tokens re-read per run. About 70% of that was mechanical turns (fetch and reset, `sdd ready`, worktrees, dispatches, merges, waits) re-reading a context made large by status narration and the user's design discussion.
- 2026-11-18: its context reached 660k tokens. Every finding passed through it three times (the review, the fix prompt, the re-review prompt), and it kept a notes file of the run, edited 111 times.
- 2026-11-22: after a compaction, its summary had lost that fix rounds go to new workers, and it resumed the same worker and reviewer round after round, past the cap.
- 2026-10-31: the run never ended, because a parallel planning session kept adding tasks and "when the ready tasks run out" never fired.

## Decision

- `sdd orchestrate` is a script that runs the loop: claim, dispatch a worker, review, fix, approve and, by the merge policy, merge. Every step is a rule over what git and the host hold (task files, PR comment markers, `sdd round`), so the run's history lives there, not in a context.
- Models run as headless agents, one per step: worker, reviewer, fix worker. Two short-lived ones handle what needs judgement: deciding a disputed finding, and triaging a failure the driver can't classify.
- The user talks to the run from an ordinary session, which starts the driver and answers from `sdd orchestrate status`. A change of scope or an answer reaches the driver through main, not through that session.
- The driver is safe to kill and restart: it derives its state again from git and the host, and keeps only what nothing else holds (settings, live agents, handback lines) in a small run file.
- A run's task set is the user's: given when it starts, and grown while it runs only by their command. Tasks planning adds to main during the run aren't taken on by themselves, so a run still ends; adding to a run is the user's deliberate choice, not a way for agents to keep one going.

## Alternatives considered

- **A model orchestrator with tighter rules** (role files, `sdd round`, short reports: what it was just before). Each of those helped, but every mechanical step was still a turn re-reading a large context, and rules still had to survive compactions.
- **The orchestrator as a long-lived model that delegates mechanics to commands.** It still holds the run's history and the user's conversation in one context.

## Consequences

- A rule of the loop is code, with tests, instead of a sentence a model may lose.
- Anything the driver can't classify goes to a triage agent or the user, so new failure modes surface as notices rather than improvisation.
- The orchestrate skill shrinks to starting the driver and relaying what it reports.
