---
title: A run takes on a task an ended run on the same machine left in progress, with its PR and worktree
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
---

## Goal

A task a run held, and left in progress when that run ended, is taken on by the next run that covers it, once nothing stops it. Today it stays in progress forever: later runs report it as "in progress outside any run on this machine" and leave it, even when the user adds it with `sdd orchestrate add`. The user has to resume its PR by hand.

Seen on shit, 2026-12-08 (dev-env `54ce7e9`):

- Run `all-4` held `landing-page` (PR #167) and `tap-to-select-sentence` (PR #170) as drafts, on questions that `blocks:` each task. Then it ended with `done`, with both still in progress.
- Both questions were answered on main.
- Run `all-6` (`--concurrency 4 --merge all --approve no`, no slugs, no targets) never took them on. `sdd orchestrate add --run all-6 landing-page tap-to-select-sentence` said "it takes them at its next pass", but the report still listed both, and their dependents, as "in-progress outside any run on this machine … this run leaves it to whoever has it".
- Fix agents started by hand then found each branch still checked out in the ended run's worktree under `../shit-worktrees/`, so `git worktree add <branch>` failed.

## Acceptance criteria

- **A run over every task covers a held task.** A run started without slugs or targets covers every task, held ones of ended runs included. `adopt_answered_holds` resumes their PRs once their questions are answered, with the notice it gives today. Test: a run with no slugs and no targets takes on an in-progress task whose open PR an ended run held, once the question that blocks it is answered.
- **`add` takes a held task on.** `sdd orchestrate add <slug>` of an in-progress task adds it to the run's coverage and takes its open PR on, through the task's lock, at the next pass. When it can't (another run that is going owns it, the lock is taken, no single open PR), the run gives a notice saying why, instead of reporting success and then leaving it. Tests for both.
- **A task whose run is dead belongs to no run.** When the run state on this machine that has a task is finished, or its driver isn't running, the task's PR may be taken on by a run that covers it:
  - `held_outside` reports which run left it and that this run takes it on, not "outside any run";
  - the ended run's lock on the task is released or taken over;
  - a run going on another machine is never overridden, since the lock decides.

  Test: a task left by a finished run on the same machine is taken on, and one whose lock another machine's run holds isn't.
- **The ended run's worktree doesn't block the task.** Taking on a task whose branch is checked out in a worktree left by an ended run reuses that worktree when it's clean and at the branch's head, or removes it and adds the run's own. A dirty one stops with a notice naming its path. Tests for the clean and dirty cases.
- The spec `sdd-orchestrate` says a task left in progress by an ended run is taken on by the next run that covers it, with a `Why:` citing the 2026-12-08 run.

## Notes

- **Why `all-6` skipped them:**
  - `covers` (`ai-workflow/features/sdd/bin/sdd-orchestrate`, about line 367) returns `slug in (self.run["allowed"] or [])` when the run has no targets. A run started with no slugs has `allowed` empty: `all-6`'s `run.json` has `"allowed": []` and `"targets": {}`. So `covers` is False for every task it didn't pick itself, and `adopt_answered_holds` skips the held ones, although both answered questions list them in `blocks`.
  - `add` evidently didn't put them in `allowed` either.
- **"Outside any run on this machine":** `held_outside` (about line 750) looks only at unfinished run states (`unfinished_states`), so a task left by a finished run, such as `all-4`, falls through to that text. It never says that the run holding it has ended.
- **Lock:** `take_owner` is the per-task lock (`refs/sdd/owner/<slug>`, its commit message names `<host>:<run>`). On 2026-12-08 no such ref was left for either task on shit's remote, so the lock wasn't what stopped them.
- **Related:** `sdd-orchestrate-named-held-task-not-taken.md` at the repo root (2026-12-03, turnos) is the same family. There the answered questions didn't list the held task in `blocks`, so `adopt_answered_holds` never saw it. Fixing that case too would close both.
