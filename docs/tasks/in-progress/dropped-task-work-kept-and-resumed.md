---
title: A dropped task's work blocks its retake instead of being resumed by it
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-16T18:53:18-03:00 axel.lijdens@gmail.com 77760c run=axel-Precision-5570:all
---

## Goal

When a run drops a task, the work its agents did stays in a branch or a dirty worktree, and `orchestrating.md` makes it the user's: "What the dropped attempt left behind that a fresh worker can't start next to (...) is the user's to save or remove: the task waits with a ping saying what, and is taken once it's gone." A retake then starts a fresh worker from main. The design assumes a drop means the task needs re-planning, but most drops don't: in turnos run `all-3` (2026-12-16), 12 of 17 drops were checks broken by main (a duplicate migration number) or by machine load, and 2 were false stalls; many had their implementation done (e.g. `kept-checks-name-typed-ids` 28 files, `link-create-confirmation-shows-preset-options` 30 files). The owner doesn't want progress lost (2026-12-16). A drop keeps all its work in git refs, a retake resumes from it with main merged in, and starting over is explicit and never deletes the old work.

## Acceptance criteria

- **At the drop** (and at a stop that hands a task to the user): a dirty worktree's changes are committed on the task's branch as `WIP: uncommitted work of the dropped attempt (<reason>)` (`--no-verify`; a detached worktree gets the `<slug>` branch first), then the worktree is removed. The local branch is kept. The run records what it kept (head, local/pushed, PR, whether a WIP commit was made). Whether the branch is pushed at the drop is a setting: committed work is pushed by default; a WIP commit stays local unless the repo opts in (it could hold an un-ignored secret).
- **The drop notice** says where the work is and how to go on: e.g. "work kept on branch X (N commits[, WIP]); `sdd release X` re-plans it, the retake resumes from the branch", instead of always "once it is re-planned, `sdd release X`".
- **Finding where to resume** (replaces the leftovers check, `in_the_way`): a local branch only → it; a remote branch only → fetched and branched from `origin/<slug>`; both, one containing the other → the newer; diverged → the task waits with a ping naming both heads. A worktree at the path on `<slug>` holding the head is reused (dirty → WIP-committed first); a worktree on another branch, or the branch checked out in another worktree, makes the task wait with a ping, as today. A closed unmerged PR: its branch is resumed as a task with no PR and the worker is told the old PR's number.
- **Before a resume**, the old head is archived as `refs/sdd/attempts/<slug>/<n>` (pushed when the branch is), so starting over can never lose it.
- **A retake after `sdd release`** (the run taking a released dropped task again) starts the worker's worktree on the task's branch at the resume head instead of detached at `origin/main`, and the worker's prompt says: it resumes an earlier attempt (branch, head, `git log origin/main..<head>`, a WIP commit if any), why that attempt was dropped and its `failed=` lines, the task or spec files changed on main since the drop, and an earlier closed PR if any. The worker merges `origin/main` (never rebases), then keeps, adapts or restarts the work from the brief and reports `resumed=kept|adapted|restarted: <why>`; the end report shows it.
- **`sdd start <slug> --branch`** run on a worktree already on an existing `<slug>` branch keeps its commits instead of failing or switching.
- **Docs**: `orchestrating.md` (the leftover paragraph, and that a drop isn't only re-planning), `role-worker.md` (a section "Resuming an earlier attempt": review the earlier commits against the brief, claim without a new branch, merge `origin/main`, the task-file conflict rule below, report `resumed=`), `working.md` step 4 (an existing `<slug>` branch from an earlier attempt is continued), the spec `docs/specs/sdd-orchestrate.md`, and the `.rendered` copies.
- **Tests** (`test_orchestrate.py`, `test_sdd.py`): a drop with uncommitted work leaves a WIP commit on the branch, no worktree, and a notice naming the branch; release then retake in the same run: the worker's cwd is on the branch at the earlier head, the prompt has the resume lines and the drop reason, no leftovers ping; remote-only branch resumed from `origin/<slug>`; diverged local/remote waits with a ping; a branch checked out elsewhere waits; the archive ref exists after a resume; `sdd start --branch` on an existing `<slug>` branch keeps its commits. The test that asserts today's leftovers ping (around test line 1029) changes.

## Notes

- Line numbers are of `ai-workflow/features/sdd/bin/sdd-orchestrate` at `bd38ff4`: `drop`/`finalize` 1618-1687 (stops the agent, removes the worktree only if clean, `drop_branch` 1643-1651 deletes the local branch once the remote has it, which then pushes the user toward `git push origin --delete` at 1661); `in_the_way`/`obstruct`/`fill_slots` 1653-1721 (the new worktree is `--detach origin/main` at 1707); `worktree_to_take` 550-577 (generalise it to local-only heads); `advance` 1401-1406 (prompt). `sdd start --branch`: `sdd` around 3225-3232 and 3299-3323.
- A predictable conflict when the worker merges main: the earlier branch may have the task file moved to `done/` (`sdd done` on the branch), while main has the release and a new claim. Rule for the worker: take main's task file, then run `sdd done <slug>` again.
- A task re-planned so the old work is wrong, or split (a new task took over criteria): the worker decides from the task diff it's given; parts belonging to another task stay in the archived ref.
- `stopped-run-leaves-tasks-to-take-on` builds the same push-and-continue for stopped runs and keeps a dropped task "the user's, as today"; share the mechanism, and that line changes with this task. `held-pr-dropped-on-transient-error` covers a dropped task **with an open PR**.
- Optional, not required here: a worker stopped because main is broken or the machine overloaded isn't a task failure; it could wait for main to move and retry, as the network-unreachable redo does (around 1227-1238), instead of a drop.
- `stall-kills-agents-waiting-on-checks` fixes the false stalls and the second-try prompt; `dropped-task-retaken-without-release` lets `add` resume without a release, and comes after this one.
