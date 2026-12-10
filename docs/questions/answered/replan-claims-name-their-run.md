---
title: Re-plan claims-name-their-run after Bugbot's finding on #60
tasks: [claims-name-their-run]
arch: []
rules: []
blocks: [claims-name-their-run]
asked: 2026-12-10
answered: 2026-12-10
---

## Question

How should `held_outside`'s notice in `claims-name-their-run` name the run's state, so it doesn't say "ended" for a run that is live, whose driver is down, that has no state here, or that is on another host?

## Context

Bugbot on the plan PR #60 (`docs/tasks/todo/claims-name-their-run.md`, line 35 at commit 307a86bf): the criterion "A run's own notices use it" has `held_outside` name the run from the lock or claim whenever no local state has the task in flight, with the text "claimed by run all-4, which ended". That situation also covers a live run that left the task, a driver that is down, missing state, and a lock on another host. The `claims` verdicts in the same task already tell those apart; the notice doesn't. The task is held until the plan is updated; re-planning it answers this question.

## Answer

Re-planned (2026-12-10, user: "whatever is best"): where no run state on this machine has the task, the notice names the run from the lock or claim and says only what can be known: "which has no state on this machine" for this host, "on <host>, which this machine can't check" for another. It never says "ended" there; the cases with local state keep `held_outside`'s current texts.
