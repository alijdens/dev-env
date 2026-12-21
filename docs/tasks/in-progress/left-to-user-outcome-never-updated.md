---
title: A PR a run left to the user reads as left to them, in the failure colour, after they merged or closed it
areas: [sdd/orchestrate]
after: []
arch: [2026-11-28-a-deterministic-driver-runs-orchestration, 2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-21T14:29:11-03:00 axel.lijdens@gmail.com 4cb7ff run=axel-Precision-5570:all-3
---

## Goal

A run leaves a PR to the user on purpose (`user-review:`, a review area, a risk above the merge policy) by finalizing its task as `user`, and never looks at it again: only the PRs the run merges itself become `merged`. So once the user merges such a PR, `sdd orchestrate status`, the progress page and the end report keep showing `user: approved; you review this task: ...` for it for as long as the run lasts. The progress page also colours that outcome as a failure: `.dropped, .user { color: var(--bad); }`. A PR waiting on the user and one they already merged both look like a dropped task.

Found on 2026-12-21 in the S.H.I.T. repo (`alijdens/shit`), run `reading-writing-feedback`, still going, with six tasks the owner had merged:

```
$ sdd orchestrate status --run reading-writing-feedback
  rendered-comment-box  user: approved; you review this task: On your Android phone: typing in a new comment, ...
  rendered-edit-field   user: approved; you review this task: On your Android phone: editing a paragraph ...
  file-transition       user: approved; you review this task: How moving between files looks: ...
```

The owner wants the run to follow what became of those PRs, and the page to tell a PR waiting on them apart from one that failed.

## Acceptance criteria

- At each refresh, a task of the run left to the user (`final` state `user`) with a PR that main has as done reads as merged by the user, e.g. `merged: by you (PR #n)`. Status, the progress page (Done table and graph) and the end report show it so, in the colour of a merge the run made (`--ok`). Reading main tells this: the implementation PR moves the task to done, and the refresh already reads main, so it takes no host call.
- A task left to the user whose PR was closed without main having it done reads as closed by the user, e.g. `closed: by you (PR #n)`, in the muted colour (`--muted`), not `--bad`: closing it was the user's decision. Only this case needs the host's PR state. It is asked only for tasks still left to the user with a PR that main doesn't have done, and not on every pass. Checking a task at most every few minutes, or only once its claim on main changes, is fine.
- A PR still waiting on the user keeps "left to you" and its reason, in the warning colour (`--warn`), in the Done table and in the graph. The graph's legend says so. `dropped` keeps `--bad`.
- The end report's "Left for your review" lists only the tasks still waiting on the user, not those they merged or closed.
- Scheduling doesn't change: dependents already start once main has the task done. A task left to the user stays out of the run's hands, as today: the run doesn't merge, close, review or release anything for it, and `rework` and a restart by name treat a PR still open as they do now. Neither does it re-ping the user.
- Tests in the style of `test_orchestrate.py`:
  - a task left to the user whose task file reaches done on main reads as merged by the user after the next refresh, in status and the end report, with no host call;
  - a task left to the user whose PR the host reports closed, still in progress on main, reads as closed by the user;
  - a PR still open stays left to the user, and the host isn't asked for its state on every pass;
  - the progress page's outcome colours: merged by the user in `--ok`, left to the user in `--warn`, closed in `--muted`, dropped in `--bad`.

## Notes

- Paths are in `ai-workflow/features/sdd/lib/sdd/`. `hand_to_user` (`orchestrate.py`) is the only way to the `user` state, through `finalize(slug, "user", reason)`; only `merged` (from `check_merge` and the merge's failure path) finalizes as `merged`. `refresh` loads main's task list into `self.list` (`load_data`), where `self.list[slug]["state"] == "done"` says main has the task done; `blocked_on` already skips such tasks. `pr_merged` and `check_merge` show how the host's PR state is read (`self.hosted("pr-state", pr)`, first word `merged`, `closed`, `open`, ...).
- The page's colours are in `orchestrate_cli.py`: the CSS line `.merged { color: var(--ok); } .dropped, .user { color: var(--bad); }`, the Done table's `<td class=` from the final state, and the graph's `kind` (any done node but `merged` is `ended`, stroked in `--bad`) and legend.
- Whether the record becomes `final.state` `merged` with a reason naming the user (and maybe a `by` field) or keeps `user` with an outcome next to it is the implementer's choice. Check what reads `final.state`: `FINAL_WORDS` and `claim_verdict`, `orphan_hint`, `run_having`/`is_let_go`, a restart by name taking on PRs left to the user (`restarted-run-forgets-left-prs`), `report`'s "Decisions awaiting acceptance" (merged tasks' `proposed=` lines) and "Left for your review", and `timing` (`final.at` ends a task's time). A task the user merged must not be taken on again, and its branch and worktree are cleaned as after a merge the run made, if `finalize` would have.
- Out of scope: a run that has ended writes no more `status.json`, so its page and `status` keep the outcome they had when it ended.
- `orchestrating.md` ("Report", and "Where it stands" if it names the outcomes) and the spec `sdd-orchestrate` change with it. The specs `user-review` and `merge-review-areas` say when a PR is left to the user ("What follows is as for any PR left to the user: they merge it, or send it back"); they don't change.
