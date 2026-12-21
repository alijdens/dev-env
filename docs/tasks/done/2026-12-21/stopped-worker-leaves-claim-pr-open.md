---
title: A worker stopped while its claim PR is open leaves a claim no run can take
areas: [sdd/orchestrate]
after: []
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-21T14:49:03-03:00 axel.lijdens@gmail.com 3e26b6 run=axel-Precision-5570:all-3
---

## Goal

A worker stopped (by `sdd orchestrate stop --now`, or with its driver) after it pushed its claim branch and before the claim PR merged leaves the task `todo` on main with a claim nobody finishes. Every later run skips it as "claimed by another run or session", since the pushed `claim/<slug>` branch is taken for someone's claim, until the user closes that PR. The next run over the task should take it, as it takes on any other task a stop left in flight.

## Acceptance criteria

- A run over a task whose only claim is an open claim PR of a run on this machine that is gone takes the task, without the user closing that PR.
- A claim PR of a run still going, of a run on another machine or with no state here, or of a session is left alone, as today.
- Tests: a run stopped with a worker whose claim PR is open, then a fresh start over the task, which takes it; and one case per claim left alone.

## Notes

- Found by reading the code while building `stopped-run-leaves-tasks-to-take-on`, not seen in a run: `claimed_elsewhere` (`ai-workflow/features/sdd/lib/sdd/orchestrate.py`) returns True for any pushed `claim/<slug>` branch, whoever pushed it. The claim commit has the `claimed:` stamp, which names the run.
- `sdd start` picks up its own pushed claim when run again from the same checkout (`own_claim`, `ops/claims.py`), but a stop removes the worktree.
