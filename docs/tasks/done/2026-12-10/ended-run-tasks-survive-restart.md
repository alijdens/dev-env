---
title: A restarted run keeps the tasks it left, a released task can be added, and a wait on a worktree is reported as such
areas: [sdd/orchestrate]
after: []
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-10T10:45:45-03:00 axel.lijdens@gmail.com 40bc25
---

## Goal

Bugbot found three bugs on PR #56 (`held-tasks-of-ended-runs-adopted`), and all three still hold on main after it merged (checked at `aaed909`):

1. **High.** Restarting an ended run by its name loses the tasks it left in progress. Example: run `all` ends with `x` held on a question; once the question is answered, `start --run all` never takes `x` on, even though `orchestrating.md` ("Starting a run") says that's how a run goes on. Cause: the new run state replaces the old one before anything reads the old one's unfinished tasks, and `left_by` skips the run's own name.
2. **Medium.** `add` refuses a task that was released back to todo, saying it's "in the run already". Cause: `not_addable` uses `covers`, which for a run over every task is true whenever an ended run here still lists the task. The run's own status then suggests that very `add`.
3. **Medium.** When an added task waits on a worktree (or on an open question) and nothing else is in flight, the run ends at once. Its report then says a restart takes the PR on, and drops the worktree reason.

## Acceptance criteria

- A run started again by its name takes on the tasks its previous state left unfinished (in progress, no final state): at once when they can be taken, or kept in `take_on` while they wait (an open question, a worktree in the way), as `add` keeps them. A test: run `all` ends with `x` held, the question is answered, `start --run all` takes `x`'s PR on; and while the question is still open, the restarted run keeps `x` and takes it once answered.
- `add` refuses a task as "in the run already" only when it is in the run's own scope: its tasks, allowed list or targets. It does not refuse because an ended run here still lists it. A test: run R1 ended with `x` held, `x` is released to todo, and `add x` to a going run over every task is accepted and the task picked.
- A run still ends once nothing it owns can move, as spec `sdd-orchestrate` says, even while an added task waits on a worktree or a question. Its report and end notice give the real reason first: the worktree to save or remove, or the question to answer. Then they say that starting the run again takes the PR on. A test: a run whose only added task waits on a worktree ends, and its report names the worktree.
- The existing test that only passes because another task keeps the run alive (`tests/test_orchestrate.py`, the add-waits-on-a-worktree case) also covers the run with nothing else in flight.

## Notes

- Restart: `cmd_start` → `Driver.start` (`bin/sdd-orchestrate`) rebuilds `self.run` and saves it. Read the previous state's unfinished tasks before that, and pass them in, as `added` is passed in. Running `adopt` again isn't enough: it returns "waits" while a question is open, and the task would be lost again.
- `covers` and `left_by` serve `held_outside` and adoption. Change only the check in `not_addable`, not what `covers` means there.
- The report text: in `held_outside`, the `ending` branch comes before the `cant_take` branch, so the restart hint hides the reason. Put the reason first and the hint after it.
- ADR `2026-11-25-runs-share-a-repo-through-git` and the answered question `ended-runs-tasks-vs-shared-repo-adr` ("a run that is gone holds nothing") are what make these tasks the restarted run's to take.
