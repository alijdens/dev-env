---
title: A run reports the tasks it was given that never started, and what holds each
areas: [sdd/orchestrate]
after: []
arch: [2026-11-28-a-deterministic-driver-runs-orchestration]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-03T21:02:42-03:00 axel.lijdens@gmail.com 212c42
---

## Goal

A run without targets (named tasks, or every task) ends `done` once nothing can move, and says nothing about the tasks in its list that never started. On turnos (run `where-and-contact-2`, 7 named tasks) it merged 4 and ended: one named task was in progress outside the run (a PR an earlier run held), and the two named after it waited on it. Notices, `wait` and the report said nothing; only the progress page's graph showed them as "prerequisite ...". A run with targets already says this (`check_targets`, and the report's "not reached" line with what holds the target); a run without targets should too, so the user learns what didn't happen and what would start it.

The run still ends: waiting on work it doesn't own could keep it going forever (`2026-11-28-a-deterministic-driver-runs-orchestration`).

## Acceptance criteria

- When a run without targets ends `done`, each task of its list that never started and isn't done gets one blocking notice saying what holds it and what moves it on:
  - a prerequisite in progress outside the run: who has it, as `held_outside` words it for targets (another run going, another run whose driver isn't running with its resume command, or a claim outside any run);
  - a prerequisite that is todo but not in the run's list: that it isn't in this run;
  - a task that is itself in progress outside the run: the same `held_outside` wording;
  - an open question or a `needs`: what `sdd ready --for <task>` reports for it.
  One notice per held task, naming every reason; tasks waiting only behind another listed task that never started say so instead of repeating its reason.
- `sdd orchestrate wait` prints those notices with the run's end (it already lists blocking notices posted since `--since` when the run has finished), and the end ping counts them ("run done: 4 merged, 0 held, 3 never started").
- The report gets a "Never started" section listing each such task with its reasons. Tasks skipped for their `needs` stay in their own section, not both.
- A run stopped by the user (`stop`) or a run with targets doesn't get these notices: the user ended the former, and targets already report what holds them.
- Tests through the driver cover: a named task behind a prerequisite held by an earlier run, a named task behind a todo prerequisite not in the list, a task itself in progress outside the run, and a run over every task in which one task stays blocked by an open question.

## Notes

- `finish_if_done` (`ai-workflow/features/sdd/bin/sdd-orchestrate`) decides the end; `end` writes the report from `status()`. `status()`'s queue lists only what could start now for a run without targets; `graph()` adds the rest of `run["allowed"]` with "prerequisite ..." states, which is where the tasks this is about already show. `report()` has the "Skipped for their needs" section and, for targets, the "not reached" lines whose wording to follow.
- `held_outside(target, task)` takes a target's name only for its wording; generalize its parameters rather than copying it.
- `sdd ready --for <slug>` (JSON) gives a task's closure and why each part is stuck; `status()` already uses it for targets.
- Since `hold-only-on-own-questions`, a run holds a PR only on a question that blocks its task, which a later run resumes. A PR held before that, on a question blocking another task, still isn't resumed by any run: this task's notice for "in progress outside the run" is what tells the user, and `rework` (which the notice can name) is what moves it on. Recording old holds is out of scope.
