---
title: A fix round merges main when the branch conflicts with it
areas: [sdd/orchestrate]
after: [fix-round-noop-not-a-failure]
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-08T15:26:18-03:00 axel.lijdens@gmail.com 7ec97a
---

## Goal

A fix agent that finds its branch conflicts with main merges main and resolves the conflict in the same round, whatever the round's findings are. Today the fix role says to change nothing the findings don't need, so a fix agent that sees a conflict leaves it, and the run only learns of it when the host turns the merge back, after a review and an approval: one more fix round and one more re-review for a conflict that was known earlier.

Seen on 2026-12-07, run `all-4`: PR #131 of task `app-header` conflicted with main in two files after another task's PR landed. The two fix agents sent to it for a spec change saw the conflict and reported `failed=merge origin/main: not done, the finding doesn't need it`.

## Acceptance criteria

- `role-fix.md`: in every fix round (a review's, one of findings in the prompt, and the final fix), before pushing, the agent checks whether the branch merges cleanly with a freshly fetched `origin/main`; when it doesn't, it merges main (a merge, never a rebase, as step 4 says), resolves the conflict, runs the checks on the result and says in the decisions comment which files it resolved. A branch that is only behind main, without a conflict, isn't merged for this.
- `role-fix.md`, `noop=` (from `fix-round-noop-not-a-failure`): a round whose branch conflicts with main isn't a no-op; it merges main and reports as any round that pushed.
- `role-rereview.md`: a merge from main whose conflicts were resolved by hand is the fix's work, so the re-review reviews the resolution, while still not reviewing what main brought in.
- The spec `sdd-orchestrate` says a fix round resolves a conflict with main it finds, with a `Why:` citing the 2026-12-07 run.

## Notes

- Role files only: `ai-workflow/features/sdd/docs/role-fix.md` (Steps 2 and 4, "The final fix", Handback for `noop=`) and `ai-workflow/features/sdd/docs/role-rereview.md` (the sentence on "a merge from main"). No driver change.
- `git merge-tree --write-tree origin/main HEAD` (exit 1 on a conflict) tells without touching the worktree; the driver's `conflicting_files` in `bin/sdd-orchestrate` uses it the same way.
- A final fix that merges main with conflicts resolved by hand already goes to a re-review: `small_final_fix` in `ai-workflow/features/sdd/bin/sdd` counts a hand-resolved merge as the fix's work. Nothing to change there.
- The driver keeps sending conflict lines from a merge the host turned back (`merge_returned`); with this, those become rarer, not obsolete: main can move after the fix round.
