---
title: A run whose tasks are all blocked by work outside it ends at once; it should stay, alert through wait, and alert again every 30 minutes with nothing moving
areas: [sdd/orchestrate]
after: []
arch: [2026-11-28-a-deterministic-driver-runs-orchestration]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-17T01:56:55-03:00 axel.lijdens@gmail.com 112408 run=axel-Precision-5570:all
---

## Goal

A run ends once nothing of its own can move: it doesn't wait on work it doesn't own (spec `sdd-orchestrate`, the run's task set). So a run started with `--allow-outside-prereqs`, whose tasks all wait on prerequisites another run will do, ends on its first pass having done nothing. The refusal offered exactly that flag as the way to "wait for it".

The owner wants a run to exist while it has work to do. It stays while any of its tasks isn't done, and ends only when they all are, or when the user stops it.

A run that is completely blocked tells the session watching it. `wait` returns at once, saying what holds each task. Then it returns again after every 30 minutes in which nothing moved, until the run moves again or is stopped. The session then checks whether something else is wrong, or the run just needs to wait longer.

Found on 2026-12-12 in the `shit` repo. Run `all-11` was going (merge all, concurrency 2), and two new tasks waited on bugs it held or had queued:

```
$ sdd orchestrate start --detach --concurrency 1 --merge all --approve no review-page-tests-to-screen threads-e2e-without-daemon
sdd orchestrate: review-page-tests-to-screen waits on prerequisites outside the run:
  versions-last-looked-flaky: bug, not in the run (name it too, or use --target review-page-tests-to-screen)
threads-e2e-without-daemon waits on prerequisites outside the run:
  sending-in-a-row-e2e-flaky: belongs to run all-11, which is going: this run leaves it to that one (wait for it, or pass --allow-outside-prereqs)
  ...
or pass --allow-outside-prereqs to start anyway

$ sdd orchestrate start ... --allow-outside-prereqs review-page-tests-to-screen threads-e2e-without-daemon
run review-page-tests-to-screen started (pid 747127); ...

$ sdd orchestrate wait --run review-page-tests-to-screen     # returned 0 at once
run review-page-tests-to-screen done
- review-page-tests-to-screen never started: prerequisite versions-last-looked-flaky isn't in this run
- threads-e2e-without-daemon never started: waits on review-page-tests-to-screen, which never started either; ...
```

The behaviour wanted: the run stays, `wait` returns once to say both tasks are blocked and by what, and the run starts `review-page-tests-to-screen` once `all-11` has merged its prerequisites.

## Acceptance criteria

- **When a run ends.** A run ends only when every task in it is done, or when the user stops it. A run whose remaining tasks can't start (behind prerequisites outside it, held questions, `needs`) stays, and its driver keeps checking main as it does today.
- **What "blocked" means.** A run is blocked when nothing of its own is in flight (no agent running, no PR it is taking on) and none of its remaining tasks can start.
- **The first alert.** When a run becomes blocked, `wait` returns as for a notice that needs the user (exit 3, with its `next:` line). The notice lists each remaining task and what holds it, with the wording the end report uses today for tasks that never started.
- **Repeated alerts.** While the run stays blocked, `wait` returns again with the same kind of notice each time 30 more minutes pass with nothing started or merged. An earlier alert the session already relayed doesn't count as activity.
- **Resetting.** Once anything moves (a task starts, a PR it takes on advances), the blocked state and the 30-minute count reset.
- **`--allow-outside-prereqs`.** The flag keeps meaning "start anyway", which now means "start and wait for them". The refusal's hint says so. The refusal itself stays, so the user still learns at start that a task waits on work outside the run.
- **Tests:**
  - a run whose only task waits on a task outside it stays going and alerts once;
  - it alerts again after 30 minutes with nothing moving, under an injected clock, not real time;
  - it starts the task once the prerequisite is done on main;
  - a run whose tasks are all done still ends.
- **Spec.** The spec's account of the run's task set says this in place of "ends once nothing of its own can move rather than wait on work it doesn't own", with the reason (this case) in its Why.

## Notes

- **Where the code is.** `ai-workflow/features/sdd/bin/sdd-orchestrate`:
  - `report_never_started` and the end it leads to, whose docstring cites the driver ADR for "ends rather than wait";
  - the refusal and its hints: `refuse_outside_prereqs` and `refuse_outside_prereqs_of_add`;
  - the reason "which is going: this run leaves it to that one".
- **The driver ADR still holds.** `2026-11-28-a-deterministic-driver-runs-orchestration` says that tasks planning adds to main don't join a run, "so a run still ends". That stays true: a run's task set is still the user's. What changes is only that a run with undone tasks waits instead of ending.
- **A run with no end in sight.** A task that can never start (a prerequisite nobody will do) keeps its run alive until the user stops it. The 30-minute alerts make sure the watching session sees that.
- **Related task.** `outside-prereqs-miss-left-prs-the-run-cant-take` (bug) changes the same refusal, for prerequisites an ended run left. Whichever lands second rebases onto the other's hints.
