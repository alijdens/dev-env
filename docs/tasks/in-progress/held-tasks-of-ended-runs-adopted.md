---
title: A run takes on a task an ended run on the same machine left in progress, with its PR and worktree
areas: [sdd/orchestrate]
after: []
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-09T22:19:59-03:00 axel.lijdens@gmail.com ba93fd
---

## Goal

A task a run held, and left in progress when that run ended, is taken on by the next run that covers it, once nothing stops it. Today it stays in progress forever: later runs report it as "in progress outside any run on this machine" and leave it, even when the user adds it with `sdd orchestrate add`. The user has to resume its PR by hand.

Seen on shit, 2026-12-08 (dev-env `54ce7e9`):

- Run `all-4` held `landing-page` (PR #167) and `tap-to-select-sentence` (PR #170) as drafts, on questions that `blocks:` each task. Then it ended with `done`, with both still in progress.
- Both questions were answered on main.
- Run `all-6` (`--concurrency 4 --merge all --approve no`, no slugs, no targets) never took them on. `sdd orchestrate add --run all-6 landing-page tap-to-select-sentence` said "it takes them at its next pass", but the report still listed both, and their dependents, as "in-progress outside any run on this machine … this run leaves it to whoever has it".
- Fix agents started by hand then found each branch still checked out in the ended run's worktree under `../shit-worktrees/`, so `git worktree add <branch>` failed.

## Acceptance criteria

- **A run over every task covers a held task.** A run started without slugs or targets covers every task, held ones of ended runs included. Their PRs are resumed once their questions are answered, with the notice `adopt_answered_holds` gives today, whether the answer was on main when the run started or lands while it runs. Tests: a run with no slugs and no targets takes on an in-progress task whose open PR an ended run held, once the question that blocks it is answered, both for an answer already on main at start and for one merged mid-run.
- **`add` takes a held task on.** `sdd orchestrate add <slug>` of an in-progress task takes its open PR on, through the task's lock, at the next pass, also in a run that already covers the task: covering it doesn't make it "in the run already" while the run hasn't taken its PR on. A PR held on a question still open isn't taken on yet, though `hold` left it without a lock: the task joins the run's coverage, the notice says it waits on that question, and the run takes it on once the question is answered, as in the first criterion. When it can't (the lock is taken, no single open PR), the run gives a notice saying why, instead of reporting success and then leaving it. Tests: an added task whose hold is answered is taken on; one whose question is still open waits and is taken on once it's answered; one whose lock another run holds isn't.
- **A task whose run is dead belongs to no run.** When the run state on this machine that has a task is finished, or its driver isn't running, the task's PR may be taken on by a run that covers it:
  - `held_outside` reports which run left it and that this run takes it on, not "outside any run";
  - the ended run's lock on the task is released or taken over;
  - a run working on the PR, on any machine, holds the task's lock and isn't overridden. A held PR has no lock (`hold` releases it), so once its question is answered the first run that covers it and takes the lock goes on with it, whichever run held it, as ADR `2026-11-25-runs-share-a-repo-through-git` says for an answered hold.

  Test: a task left by a finished run on the same machine is taken on, and one whose lock another machine's run holds isn't.
- **The ended run's worktree doesn't block the task.** Taking on a task whose branch is checked out in a worktree left by an ended run reuses that worktree when it's clean and at the branch's head, or removes it and adds the run's own. A dirty one stops with a notice naming its path. Tests for the clean and dirty cases.
- The spec `sdd-orchestrate` says a task left in progress by an ended run is taken on by the next run that covers it, with a `Why:` citing the 2026-12-08 run.

## Notes

- **Why `all-6` skipped them:**
  - `covers` (`ai-workflow/features/sdd/bin/sdd-orchestrate`, about line 367) returns `slug in (self.run["allowed"] or [])` when the run has no targets. A run started with no slugs fills `allowed` at start with the tasks then in todo, tech-debt or bug (`all-6`'s `run.json` had `"allowed": []` and `"targets": {}`), so an in-progress held task is never in it: `covers` is False for it, and `adopt_answered_holds` skips it, although both answered questions list it in `blocks`.
  - `adopt_answered_holds` runs only at start and after an `add` that added something; `check_task_on_main` resumes on an answer only the tasks already in the run's `tasks`. A held task of an ended run whose question is answered mid-run is never looked at again.
  - `add` refused nothing here, but once a run covers held tasks, `not_addable` would answer "is in the run already" for one (it checks `covers`), and the PR still wouldn't be taken on.
- **"Outside any run on this machine":** `held_outside` (about line 750) looks only at unfinished run states (`unfinished_states`), so a task left by a finished run, such as `all-4`, falls through to that text. It never says that the run holding it has ended.
- **Lock:** `take_owner` is the per-task lock (`refs/sdd/owner/<slug>`, its commit message names `<host>:<run>`). On 2026-12-08 no such ref was left for either task on shit's remote, so the lock wasn't what stopped them.
- **Related:** `sdd-orchestrate-named-held-task-not-taken.md` at the repo root (2026-12-03, turnos) is the same family. There the answered questions didn't list the held task in `blocks`, so `adopt_answered_holds` never saw it. Fixing that case too would close both.
