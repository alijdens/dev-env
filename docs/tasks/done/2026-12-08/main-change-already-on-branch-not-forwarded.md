---
title: A change on main the task's branch already has isn't sent to a fix round
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-08T14:50:52-03:00 axel.lijdens@gmail.com 80e402
---

## Goal

A run sends a fix round "task changed on main" only for a change the task's branch doesn't already have. Today a spec change that merged just before the task's claim, between two refreshes of the run, reaches the task as a change to implement although its branch started after it. The fix agent finds nothing to do, and two such rounds drop the task.

Seen on 2026-12-07, run `all-4` (`--concurrency 4 --merge all --approve no`): the run merged `comment-button-visible`, which changed the spec `viewer-feedback`, then the claim of `app-header`, which links that spec. The worker's branch started from main after both. The next refresh diffed `main_seen..new`, found the spec modified and sent `app-header` a fix round for it; two fix agents found the spec identical on the branch and on main, and the task was dropped, blocking five dependents until the user sent it back with `sdd orchestrate rework`.

## Acceptance criteria

- A change on main to the task's file or a spec it links is sent to the task's next fix round only when the commit on main that last changed that file isn't in the task's branch. Tests:
  - a spec change merged before the claim, seen by the same refresh that first sees the claim, sends no fix round, and the run moves on to review and approval as for an unchanged task;
  - a spec change merged after the branch was pushed reaches the next fix worker as today (`test_a_task_changed_on_main_reaches_its_next_fix_worker_but_its_own_claim_does_not` keeps passing);
  - a spec change merged while the worker hadn't pushed yet, one its branch doesn't have, reaches the fix round that follows the worker's PR;
  - when the branch has some of the changed files and not others, the fix round names only the others.
- The notice "its task or spec changed on main; a fix worker gets the change" is given only for a change that is sent, not for one the branch already has.
- The spec `sdd-orchestrate`, "A run applies the plan; the user changes it", says the driver forwards a change the task's branch doesn't already have, with a `Why:` citing the 2026-12-07 run.

## Notes

- Code: `refresh` and `check_task_on_main` in `ai-workflow/features/sdd/bin/sdd-orchestrate` record the change; the next step's dispatch (the block that carries `inbox` into a fix prompt, in the method that reads `sdd round`'s `next`) sends it. Tests go in `ai-workflow/features/sdd/tests/test_orchestrate.py`, next to the existing "changed on main" test, using `world.on_main`.
- Decide whether the branch has the change when the fix is dispatched, against the PR's head (`origin/<slug>`, which a worker's push updates in the driver's repo without a fetch, as `take_on_pr` and `probe_base` already rely on), not at refresh: at refresh the worker may not have branched or committed yet, so a check there can't tell what its branch will hold. So refresh records, per changed file, the commit on main that last touched it as of the new main (`git log -1 <new> -- <file>`), and the dispatch keeps a file only when that commit isn't an ancestor of the head (`git merge-base --is-ancestor`); when git can't tell (the branch is missing, an error), the change is sent. A later change to the same file replaces the recorded commit. The notice moves to the dispatch, given when something is sent; a change the branch already has leaves no trace.
- Once sent, a change becomes today's inbox line, so a failed fix hands it back unchanged and it isn't checked again; carry the field into `new_task` and read it with `.get` so a run resumed from an older run file still works.
- Testing a change merged while the worker hadn't pushed needs the harness to split `open_pr` into claiming and branching, then committing, pushing and opening the PR, so a test can move main between the two with a refresh in between (`finish_running_worker` takes the second half).
- Don't compare file contents between the branch and main: a task that links a spec with `spec:` may change that spec itself, so a different file doesn't mean a missing change.
- Today the inbox holds plain lines, carried into a prompt and handed back on a failed attempt (`carry`, `hand_back`). A recorded change needs the same: a fix agent that fails must get it again. Keeping the changes apart from the inbox until dispatch, and turning the ones still missing into the existing line, keeps the prompt as it is.
- When every recorded change is already on the branch and nothing else waits in the inbox, no fix round is dispatched for it: the PR goes on to whatever `sdd round` says next.
- Independent of `fix-round-noop-not-a-failure`, which stops a fix round that finds nothing to do from counting as a failure; together they keep a task from being dropped for this.
