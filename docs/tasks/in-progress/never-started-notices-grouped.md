---
title: A run's never-started notices name only what the user can act on, grouped by reason
areas: [sdd/orchestrate]
after: []
arch: [2026-11-28-a-deterministic-driver-runs-orchestration]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-03T22:51:06-03:00 axel.lijdens@gmail.com 1a082c
---

## Goal

Since `named-tasks-never-started-reported`, a run without targets that ends `done` posts one blocking notice per listed task that never started. In a run over every task that ends with its budget spent, that is one line per task of the backlog in `wait`'s output, each saying the same thing, and most of them need nothing from the user: the budget was theirs, and a task waiting behind another never-started task is moved on by whatever moves that one. The notices should be the few things the user can act on; the report keeps the full list.

## Acceptance criteria

- A task whose only reasons are the spent budget, the run ending before it started, or waiting on another listed task that never started gets no blocking notice. It stays in the report's "Never started" section, with its reasons, and in the end ping's count.
- Tasks with the same reasons share one blocking notice that names them all ("a, b, c never started: prerequisite x is held on question q"), so a prerequisite holding many tasks is one notice, not one per task.
- The report's "Never started" section still lists every such task with its reasons, as now.
- Tests through the driver cover each reason `report_never_started` gives that has none yet: a prerequisite held on a question in this run, a prerequisite left to the user or dropped in this run, a prerequisite skipped for its `needs`, and the spent budget. Plus: a run over every task with a spent budget and several unstarted tasks posts no notice for them, and two tasks behind the same held prerequisite share one notice.

## Notes

- `report_never_started` in `ai-workflow/features/sdd/bin/sdd-orchestrate` builds the reasons per task and posts the notices; `report()` writes the "Never started" section from `status()["never_started"]`, and `end` the ping's count. `watch` prints every blocking notice posted since `--since`, which is where the flood shows.
- The tests of `named-tasks-never-started-reported` in `ai-workflow/features/sdd/tests/test_orchestrate.py` show how to set up each case.
