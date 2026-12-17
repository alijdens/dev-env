---
title: Move sdd-lib-and-ports's test_sdd.py timing criterion to sdd-swappable-test-suite?
tasks: [sdd-lib-and-ports]
arch: [2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
blocks: [sdd-lib-and-ports]
asked: 2026-12-17
answered: 2026-12-17
---

## Question

`sdd-lib-and-ports` has the acceptance criterion "`test_sdd.py` dropping from ~6–12 minutes to under ~20 seconds sequentially (~3–6s with `pytest -n 8`)", which PR #103 doesn't meet. What should happen to it?

- **Move it** to `sdd-swappable-test-suite`: drop it from this task, with a dated line in the task's Notes naming where it went, and merge PR #103 as it is.
- **Keep it**: PR #103 stays open until the suite meets it, which needs in-memory fakes this task doesn't build.
- **Loosen it** to what real `git` allows (e.g. under ~60s sequentially) and keep it on this task.

## Context

- The criterion is the last bullet of the task's Acceptance criteria (`docs/tasks/done/2026-12-17/sdd-lib-and-ports.md`). PR #103 moves `bin/sdd` into `lib/sdd/` and runs `test_sdd.py` in process through `sdd.cli.invoke()` instead of ~1,230 subprocesses.
- Measured: the worker saw 33–85s sequentially and 16s with `-n 8` while other sessions kept 7–21 of the machine's 20 cores busy (PR #103 description, "Not met / judgement calls"); the round 1 review measured 236 passed in 59.8s sequentially at commit `9de0070` (load average ~11). Before this PR it took 6–12 minutes.
- What remains is mostly the ~3,400 real `git` processes the tests start. This task doesn't add fakes for them: the ADR `2026-12-17-ports-and-dst-for-sdd-testing` (Decision, second bullet) puts the tests on `FakeVcs`/`FakeHost`, and `sdd-swappable-test-suite` (`docs/tasks/todo/sdd-swappable-test-suite.md`, Acceptance criteria, fourth bullet) already requires the default `pytest ai-workflow/tests ai-workflow/features` to pass in under 15 seconds, which covers this criterion.
- Meanwhile the task is marked done in PR #103 and this question holds the PR. Dropping or moving a criterion is the user's call (`orchestrating.md`, "What the orchestrator doesn't decide", per the round 1 review).

## Answer

**Move it.** Drop the timing criterion from `sdd-lib-and-ports` and merge PR #103 as it is: it already cuts `test_sdd.py` from 6–12 minutes to ~60s, and `sdd-swappable-test-suite`'s acceptance criterion (the default `pytest ai-workflow/tests ai-workflow/features` under 15 seconds, sequential or `-n 8`) covers and supersedes it once `FakeVcs`/`FakeHost` replace real `git`. PR #103 adds a dated line to the task's Notes saying the criterion moved to `sdd-swappable-test-suite`.
