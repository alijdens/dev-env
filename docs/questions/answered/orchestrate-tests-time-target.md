---
title: Accept 2m48s for test_orchestrate.py in orchestrate-in-process-sdd, or require under ~2 min there?
tasks: [orchestrate-in-process-sdd, sdd-swappable-test-suite]
arch: [2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
blocks: [orchestrate-in-process-sdd]
asked: 2026-12-18
answered: 2026-12-18
---

## Question

`orchestrate-in-process-sdd`'s last acceptance criterion asks that `test_orchestrate.py` pass "in under ~2 minutes sequentially (even before switching to `FakeVcs`)". PR #111 gets it to 2m48s. Which?

- **A: accept 2m48s here.** The task's file gets a dated line saying the time target moved to `sdd-swappable-test-suite`, which already requires the stricter "under 15 seconds" once the suite runs on `FakeVcs`/`FakeHost`/`MemoryStore`.
- **B: require under ~2 min in this PR.** That means changing what the driver asks the remote on each tick (fewer fetches, `ls-remote`s and pushes), a behavior change beyond this task's move-and-route-through-ports scope.

## Context

- Criterion: `docs/tasks/done/2026-12-18/orchestrate-in-process-sdd.md`, "Acceptance criteria", last bullet. The PR moves the task to `done` with that criterion unmet and no dated line; `ai-workflow/features/sdd/docs/reviewing.md`, "Task state", requires such a line, naming where the criterion went, for a criterion left out. Raised as finding 2 of PR #111's round-1 review.
- The time: 2m48s for the file's 298 tests, sequentially on an idle machine, down from about 33 min before the PR (the PR description, "Tests": the worker's measurement, not checked again here). The PR description puts almost all the remaining time on git processes: the driver's per-tick fetches, `ls-remote`s and pushes, and the test harness's own commits and pushes to a bare remote.
- `docs/tasks/todo/sdd-swappable-test-suite.md` (after `sdd-fake-vcs-and-contract-tests`) moves `test_orchestrate.py` onto fake ports and requires the default suite to pass in under 15 seconds (its "Acceptance criteria"). The ADR `2026-12-17-ports-and-dst-for-sdd-testing` (Intent) aims at single-digit seconds by default.
- Meanwhile: the PR is held as a draft, with the rest of its round-1 findings fixed. With A, the only cost is a slower suite until `sdd-swappable-test-suite` lands. With B, this PR grows a change to the driver's remote traffic, which the review would have to judge as behavior, not a move.

## Answer

**A: accept 2m48s here.** Drop the time criterion from `orchestrate-in-process-sdd` and keep PR #111 a move through the ports, with no change to the driver's remote traffic. The time target moves to `sdd-swappable-test-suite`, whose acceptance criteria (the default suite under 15 seconds on the fake ports) cover it. PR #111 adds a dated line to the task's Notes saying the criterion moved there.
