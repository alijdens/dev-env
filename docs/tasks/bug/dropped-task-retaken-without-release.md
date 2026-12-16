---
title: A dropped task with no PR can't be taken back into a run without a release
areas: [sdd/orchestrate]
after: [dropped-task-work-kept-and-resumed]
arch: []
rules: []
spec: [sdd-orchestrate]
---

## Goal

A dropped task that is still claimed and has no PR has no way back into a run except `sdd release` (a PR to main moving it to todo, then a fresh claim): `add` refuses it ("no open PR"), a new run never takes it, and a released one is refused by `add` as "in the run already". A task dropped before its claim can never come back to the run that dropped it, even after its task file changes on main, which `orchestrating.md` promises ("Once main has it released (`sdd release`) or with changed prerequisites, the run takes it again"). When the drop was the environment (main broken, load), the user wants it resumed, not re-planned: `add` (and a run started naming it) resume a dropped task directly, and starting over or resuming from another ref is a flag.

Found on 2026-12-16 in turnos run `all-3`: 16 tasks dropped with work on local branches and no PR; none could be put back except through release.

## Acceptance criteria

- `sdd orchestrate add <slug>` on a task this run (or an ended run of this machine) dropped, still in progress on main with no open PR, takes it through the task's lock (`take_owner`) without a release, and resumes it as in `dropped-task-work-kept-and-resumed`: worktree on the branch, prompt saying it is already claimed and resuming, the drop reason. Its `earlier` history is kept. A run started naming it does the same.
- `add` of a dropped task that was released to todo resumes it too, instead of "in the run already".
- A dropped task becomes retakeable when its task file or specs change on main after the drop (detected by commit, as `forward_changes` does), not only on release; this covers a task dropped before its claim.
- `--fresh` on `add`/`start`: archive the old head (`refs/sdd/attempts/<slug>/<n>`), then the worker starts from `origin/main`. `--from <ref>` on `add`/`start`: resume from that ref (e.g. a branch the user renamed `<slug>-dropped`). `--from local|remote` settles diverged heads.
- The CLI-side check `refuse_outside_prereqs_of_add` agrees with the driver on what `add` takes.
- `take_on_pr` keeps the `earlier` history of a dropped task, as the retake in `fill_slots` does.
- `orchestrating.md` "Adding tasks" says `add` resumes a dropped task, and the drop notice says `add <slug>` resumes it.
- Tests: `add` of a dropped in-progress task with no PR is taken without release and resumed with `earlier` kept; `add` of a task dropped before its claim after its task file changed on main is retaken; `--fresh` leaves the archive ref and starts from main; `--from <ref>` resumes from it; a run started naming a dropped task resumes it.

## Notes

- Line numbers are of `ai-workflow/features/sdd/bin/sdd-orchestrate` at `bd38ff4`: `adopt_one` 460-494 refuses with "no open PR" at 476-481; `not_addable` 844-861 says "in the run already" at 859-860; `newest_record`/`run_having` 2284-2297 (return a dropped record when asked; a new run skips claimed tasks with no PR at 2281 and 2293); `retakeable` 1664-1672; `take_on_pr` 539-546 drops `earlier`, `fill_slots` keeps it at 1716; `forward_changes` 1012-1025; CLI check `refuse_outside_prereqs_of_add.taken_on` 2600-2604; argparse for `add`/`start` and the control file for the new flags.
- `held-pr-dropped-on-transient-error` (criteria 3 and 4) covers the same for a dropped task with an open PR; keep the two consistent.
