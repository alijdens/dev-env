---
title: A waiting retake's recovery steps can resume without the work, or commit a conflicted pop
areas: [sdd/orchestrate]
after: []
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-20T15:30:48-03:00 axel.lijdens@gmail.com cfd813 run=axel-Precision-5570:all-2
---

## Goal

When a reused worktree has uncommitted work and its branch is behind a newer pushed head, `resume_point` (`ai-workflow/features/sdd/lib/sdd/orchestrate.py`) makes the retake wait. Its notice tells the user to "stash it, `git merge --ff-only origin/<slug>` and pop it there, or set it aside". The next refresh treats the worktree as ready once it is clean or no longer behind, so a user part-way through those steps can lose work:

1. **Stashed but not yet popped.** The worktree is clean, so the retake resumes and the stashed work is left out of it.
2. **A pop that conflicts.** `commit_wip` runs `git add -A`, which marks unresolved paths as resolved, and commits the conflict markers as the WIP commit.

Found by Cursor Bugbot on PR #86 (`62a30bb`, "Recovery steps can resume unfinished work"). The user deferred it so the PR could land.

## Acceptance criteria

- `commit_wip` doesn't commit a worktree with unmerged paths. The task waits for the user with a notice naming them.
- The notice's recovery steps leave no state where the worktree looks ready while the work is set aside. For example, commit the work and rebase it onto the pushed head instead of stashing it.
- Tests: a conflicted pop waits instead of being committed, and the documented recovery steps resume with the work on the newer head.

## Notes

- PR #86's `test_uncommitted_work_in_a_reused_worktree_behind_its_pushed_head_waits_once_for_the_user_to_bring_it_onto_that_head` covers the wait and a clean fast-forward, not these two states.
