---
title: A stopped run leaves its tasks in flight for another run to take on, not to the user
areas: [sdd/orchestrate]
after: [restarted-run-forgets-left-prs]
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-20T16:23:41-03:00 axel.lijdens@gmail.com 9cbd4f run=axel-Precision-5570:all-2
---

## Goal

`sdd orchestrate stop` (with or without `--now`) ends a run with tasks in flight. Today it finalizes each as left to the user ("the run stopped before this task's next step") and deletes its lock, so no run takes it on again, whoever starts it: a fresh start naming it, the same run started again by name, or a run over every task. Stopping a run isn't handing its work to the user: the owner wants the work pushed and continued by the next run from where it was left off (owner, 2026-12-12). A stopped task's branch is pushed with what it has, and the task stays in progress, left by an ended run, for any run over it to take on at its next step.

Found on 2026-12-12 in the S.H.I.T. repo (`alijdens/shit`), run `review-bar`, task `version-chip`, PR #860 open and not yet reviewed:

```
$ sdd orchestrate stop --run review-bar
  -> version-chip  #860  user: the run stopped before this task's next step
$ sdd orchestrate start --detach --concurrency 1 --merge all --approve no version-chip
  -> version-chip never started: it is in-progress, claimed by run review-bar (ended, after it left it to you): this run leaves it to whoever has it
$ sdd orchestrate start --detach --run review-bar --concurrency 1 --merge all --approve no version-chip
  -> version-chip never started: it is in-progress, claimed by run review-bar, which has no state on this machine: this run leaves it to whoever has it
$ sdd orchestrate claims
  version-chip: an orphaned task goes on with `sdd orchestrate add <slug>` to a run going, `sdd orchestrate start --detach <slug>`, or `sdd release <slug>`
$ sdd orchestrate start --detach --concurrency 1 --merge all --approve no version-chip
  -> version-chip never started: ... which has no state on this machine: this run leaves it to whoever has it
```

## Acceptance criteria

- A stop leaves each task in flight unfinished, not left to the user: its branch is pushed with the work it has (a running agent's commits, with `--now` too), and the run records it as left by an ended run, at the step it was on (worker, review, fix, merge).
- Any run over that task takes it on, as it takes on a PR an ended run left held on an answered question: a fresh start naming it, a target waiting on it, the ended run started again by name, a run over every task, and `add`. It goes on from the step it was on: a PR not yet reviewed is reviewed, a fix round is fixed, an approved one goes to the merge policy. A task stopped before its PR was opened goes on from its pushed branch.
- The end report and status list such a task as "stopped: left for the next run", not as the user's, and don't ping the user for it.
- A PR the run leaves to the user on purpose (`user-review:`, a review area, the risk over the merge policy) stays the user's, as today. A dropped task stays out of the run until re-planned, with its work kept on its branch for the retake to resume (`dropped-task-work-kept-and-resumed`).
- `sdd orchestrate claims` and `start` agree: a task `claims` calls orphaned with "goes on with `sdd orchestrate start --detach <slug>`" is taken on by that start.
- Tests:
  - a run stopped with one PR unreviewed and one task with its worker running (`--now`): a fresh start naming both takes both on from their steps;
  - the same with the stopped run started again by name, and with `add` to a run going;
  - a PR left to the user for `user-review:` before the stop isn't taken on by any of these.

## Notes

- `finish_if_done` (`ai-workflow/features/sdd/lib/sdd/orchestrate.py`) calls `finalize(slug, "user", "the run stopped before this task's next step")` for the tasks with no agent while stopping, and `finalize` deletes the lock (`release_owner`). From then on `newest_record`/`run_having` return nothing for a final record and `left_unfinished` drops it, so `held_outside` falls back to the claim stamp and answers "leaves it to whoever has it", and `adopt` skips it. `claim_verdict` reads only `run.json`, which is why `claims` calls the task orphaned while `start` won't take it.
- A distinct record state (or no `final`) that `left_unfinished`, `run_having` and `left_by_ended_run` count as "left by an ended run" covers every way in at once; keeping the lock, named for the stopped run, lets `take_owner` hand it over as it does for a held PR.
- `restarted-run-forgets-left-prs` fixes the restart by name for tasks left to the user; its last test criterion ("another run naming them still leaves them to the user, as today") is replaced by this task's for stopped tasks: a stopped task isn't the user's. This task comes after it, since both change how `finalize`d tasks carry over.
- `dropped-task-work-kept-and-resumed` already keeps a stopped task's work: at the stop, `keep_work` WIP-commits the worktree's uncommitted changes on the task's branch, pushes the branch as the run's `push_dropped` setting says (committed work by default, not the WIP commit) and removes the worktree, and any later pick resumes from the branch (`resume_point`). Build the push on that mechanism rather than a second one; what this task adds is that the task stays in progress for the next run, which goes on from its step.
- The tests in `test_orchestrate.py` that pin today's behaviour (a stop finalizing as `user`, a named task an ended run "left to you" never starting) change with it, and so do `orchestrating.md` "Changing the run" (`stop`) and "Inputs" (what a run takes on).
- 2026-12-20: one case of the second criterion isn't met here: a worker stopped while its claim PR is still open leaves a claim no later run takes. Bug `stopped-worker-leaves-claim-pr-open` has it.
