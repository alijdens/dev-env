---
title: A run holds a PR only on a question that blocks its task
areas: [sdd/orchestrate]
after: []
arch: [2026-11-28-a-deterministic-driver-runs-orchestration]
rules: [2026-10-31-the-user-owns-the-decisions]
spec: [sdd-orchestrate]
claimed: 2026-12-03T19:37:30-03:00 axel.lijdens@gmail.com 05ae7e
---

## Goal

A run holds a PR only on a question the user's answer releases, so every held PR is resumed once the question is answered. Today the driver holds on whatever a worker reports as `held=`, and three kinds of hold strand the PR: the run ends "done" with it open, and only a `rework` gets it going again (seen on turnos, PRs #1990, #1999, #2010, #2302):

- `held=none`, a worker filling in a key that didn't apply: no question by that name exists.
- A note written as a hold (a conflict between two PRs): nothing to answer.
- A question that blocks another task, not this one: the user answers it, but answered holds are resumed only for tasks the question blocks (`adopt_answered_holds`), so this PR never is, and the other task waits on it.

`working.md` (step 5) and `role-worker.md` (its `held=` line) already say what a hold is: a question that blocks the task itself; one that decides how a later task is built blocks that task instead. The driver doesn't enforce it.

## Acceptance criteria

- A PR is held on `held=<q>` only when `q` is an open question, in the PR branch's data or on main, whose `blocks` names the task. Every hold the run makes is then one `adopt_answered_holds` resumes once `q` is answered.
- A question that blocks only other tasks doesn't hold the PR: it rides in the PR, the PR goes on to review and merge by the run's policy, and the run's report lists the question among those raised. A test covers the reported case: the question blocks a later task the PR's task is a prerequisite of; the PR merges, and the later task is startable once the question is answered on main.
- Any other `held=` value (`none`, a note, an unknown slug) doesn't hold the PR: it goes on, and the task's report line says the worker reported a hold that names no open question blocking the task, with the value.
- A handback key whose value is `none` (or empty) counts as absent: `rejected=none` and `failed=none` no longer appear in the report as a rejected finding and a failed step.
- `role-worker.md` and `role-fix.md` (and any other role file with the same key list) say a key that doesn't apply is left out, never written as `none`.
- Tests pin each case above through the driver (a worker's and a fix worker's handback), as the existing hold tests do.

## Notes

- Where it happens: `after_work` in `ai-workflow/features/sdd/bin/sdd-orchestrate` calls `hold` on `first(report, "held")` unchecked; `hold` ships the question from the task's worktree to main and parks the PR. `adopt_answered_holds` is the resume side. `values`/`first` read the handback lines, `keep_for_report` keeps some of them for the report.
- The question is on the PR branch when a worker just asked it (`sdd ask ... --blocks <slug>` in the task's worktree); one asked earlier can be on main only. Read it from the task's worktree first, then main.
- Not holding on another task's question also stops the run from shipping a question that names a task existing only on the PR branch (a split): that question now reaches main with the PR, where the task exists too.
- Out of scope: a hold whose question is answered on main before the hold ships (idea `hold-answered-before-it-ships`).
- The bug reports this closes are in the user's checkout, not in the repo: `sdd-orchestrate-held-on-none.md`, `sdd-orchestrate-held-pr-not-resumed-when-question-blocks-another-task.md`. Their content is summarized above.
