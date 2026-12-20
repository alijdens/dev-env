---
title: A driver that dies mid-pick leaves a clean worktree in the way, or a worker it starts again
areas: [sdd/orchestrate]
after: []
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-20T14:33:50-03:00 axel.lijdens@gmail.com d24cf2 run=axel-Precision-5570:all-2
---

## Goal

A pick in `fill_slots`/`take` (`ai-workflow/features/sdd/lib/sdd/orchestrate.py`) creates the task's worktree, saves the task's record, starts its worker with `advance`, and saves again. Two short windows are left between those steps where a driver that dies leaves a restart in the wrong state:

1. **Between `git worktree add` and the first save.** A fresh pick's detached worktree at `origin/main` exists, but no record names it. The restart picks the task again, and `resume_point` reads the clean worktree as an earlier attempt on another branch, so the task waits for the user to remove a worktree no worker ever used.
2. **Between the worker's start and the second save.** The record says the task has no agent. The restart's `advance` starts a second worker. The first one runs in its own session (`start_new_session`) and can still be working in the same worktree.

Both windows predate `dropped-task-work-kept-and-resumed` (PR #86). Before it, the record and the worker were saved only at the end of the pass, so the windows ran to the end of the pass. PR #86 saves at each step, which narrows both to the time between a command returning and the next save, with no network step in either. Found by Cursor Bugbot on PR #86 (`bd4d2c3`), and deferred so the PR adds no more recovery machinery.

## Acceptance criteria

- A restart after a driver died between creating a fresh pick's worktree and saving its record takes the task without waiting on the user. For example, a clean, detached worktree at the task's path with nothing beyond main isn't an earlier attempt. Another run's worker that may be in it is still respected (ADR `2026-11-25-runs-share-a-repo-through-git`).
- A restart after a driver died between starting a worker and saving it doesn't start a second worker in the same worktree. For example, the agent's session or log is recorded before the process starts, and the restart finds it.
- Tests: one per window, each killing the driver at that point and asserting what the restart does.

## Notes

- PR #86's tests `test_a_driver_that_dies_once_its_pick_has_a_worktree_finds_the_task_after_a_restart` cover a death just after each save. They don't cover a death inside these windows.
