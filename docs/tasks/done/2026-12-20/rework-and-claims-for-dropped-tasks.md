---
title: rework refuses a dropped fix round and claims offers commands that don't take a dropped task
areas: [sdd/orchestrate]
after: [dropped-task-retaken-without-release]
arch: [2026-11-18-review-state-lives-in-pr-comments]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-20T15:46:05-03:00 axel.lijdens@gmail.com cdb811 run=axel-Precision-5570:all-2
---

## Goal

Two commands point the user at dead ends for a dropped task. `sdd orchestrate rework` refuses a PR whose last review round has no answering fix, which is exactly what a run leaves when it drops a task during a fix round. And `sdd orchestrate claims` (and `orchestrating.md`, "Finding orphaned claims": "`add`, `rework` and `sdd release` take an orphan on") offers `add` and `start --detach` for a dropped task with no PR, which before `dropped-task-retaken-without-release` don't take it. Each command must either take the task or name the one that does.

Found on 2026-12-14 in turnos: PR #2684 (`confirmation-names-conflict-dismiss`) was dropped after its fix agent ended twice without a usable report; `rework` refused it because its last round was unanswered.

## Acceptance criteria

- `rework <slug> -m ...` on a PR whose last round is unanswered goes through: the user's findings join that round's findings for the next fix worker (as inbox findings), or, if that can't be made consistent with the round bookkeeping, `rework` says that `sdd orchestrate add <slug>` resumes it. The drop reason reaches the next fix worker as an inbox line.
- `claims` names, for each orphaned or dropped task, a command that takes it on in its state, and for a dropped one with no PR `add <slug>`, saying that it prints what taking it back would override and that `--force` does it once the user agrees (`dropped-task-retaken-without-release`); `claims` doesn't print the `--force` command itself. `orchestrating.md` "Finding orphaned claims" and "Sending a PR back" agree with the code.
- The bug text of `held-pr-dropped-on-transient-error` says `rework` refuses a dropped task as "in flight"; the check (around line 2620) has excluded tasks with `final` since 2026-11-28 (`16e76c3e`). Check which is right and correct that task's text if it is stale.
- Tests: `rework` on a dropped PR with an unanswered round is taken on (or points to `add`); `claims` names, for a dropped task with no PR, the `add` that leads to taking it back, and not a `start --detach` or an `add` that just refuses it.

## Notes

- Line numbers are of `ai-workflow/features/sdd/bin/sdd-orchestrate` at `bd38ff4`: `rework`'s refusal at 2628-2629; `claims` hints at 2693-2696.
