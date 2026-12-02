---
title: The user owns the decisions; agents build within them and bring the rest to the user
status: accepted
date: 2026-10-31
areas: [sdd]
supersedes: []
amends: []
---

# The user owns the decisions; agents build within them and bring the rest to the user

## Rule

Agents implement, review and propose. A decision (an ADR, a business rule, a principle, a change to an accepted one, an answer to a question) is the user's: an agent that needs one records it as a question or a proposed record and goes on with what doesn't depend on it.

## Why

The workflow lets agents work autonomously so the user can spend their attention on the decisions that matter, not on the mechanics. A decision an agent settles on its own looks done and isn't the user's.

Cases: in a day-long run (2026-10-31), findings that changed an accepted decision were resolved by the orchestrator, one of them wrongly and reverted a round later, or parked as proposed ADRs the user never saw; held PRs were added, with the question shipped to main so it shows. A task that a later decision had invalidated carried that only as a Notes line, so a worker was spawned to discover it (2026-10-30).
It costs runs waiting on the user, which is why held PRs, blocking questions and pings exist: the wait should be visible and cheap to clear.

## Questions it answers

- A review finding says the PR contradicts an accepted ADR: may the fix worker change the ADR? No: the PR is held on a question.
- A worker needs a design choice the task left open and no record settles: decide or ask? Settle it from the records if they answer it; otherwise record the question, and keep the assumption visible.
- May the orchestrator merge a PR that adds a proposed ADR? Under the merge policy, yes, but the report lists the record as awaiting acceptance: merging it doesn't make it the user's.
- Must every small choice in a PR go to the user? No: what no record covers and nothing later depends on is the worker's, stated in the PR.
