---
title: A dropped task with no PR can't be taken back into a run without a release
areas: [sdd/orchestrate]
after: [dropped-task-work-kept-and-resumed]
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: [2026-10-31-the-user-owns-the-decisions]
spec: [sdd-orchestrate]
claimed: 2026-12-20T13:25:28-03:00 axel.lijdens@gmail.com 79ca58 run=axel-Precision-5570:all-2
---

## Goal

A dropped task that is still claimed and has no PR has no way back into a run except `sdd release` (a PR to main moving it to todo, then a fresh claim): `add` refuses it ("this run can't take its PR on: it has no open PR") and a new run never takes it. A task dropped before its claim comes back to the run only with `add` or changed prerequisites, not when its task file or specs change on main. When the drop was the environment (main broken, load, the account's usage limit), the user wants it resumed, not re-planned: `--force` on `add` and `start` takes such a task back directly, and starting over or resuming from another ref is a flag.

Forcing overrides a drop and a claim, so it is the user's call (rule `2026-10-31-the-user-owns-the-decisions`): the command without the flag says what it would take over and override, and a session shows the user that and gets their yes before it runs the flag.

Found on 2026-12-16 in turnos run `all-3`: 16 tasks dropped with work on local branches and no PR; none could be put back except through release. Again on 2026-12-19 in the S.H.I.T. repo, run `reading-writing-feedback`: the account's usage limit dropped the three tasks in flight (`usage-limit-pauses-run`); the next day `add` took the one with an open PR and refused `live-changes-in-place` (5 commits, pushed) and `rendered-comment-box` (a WIP commit, local only), which took two release PRs. The user: "isn't there a way to force it to take them, for situations like this one?", and they want to be asked before it is done.

## Acceptance criteria

- **Without `--force`, the command says what forcing would do, and changes nothing.** `sdd orchestrate add <slug>` (or a `start` given the slug) on a task a run of this machine dropped, still in progress on main with no open PR, fails in the terminal, nothing added or started, the other slugs given included. For each such task the error says:
  - what it would take over: the branch and head it resumes from, how many commits main lacks, whether a WIP commit is among them, and whether they are pushed or local only; or that nothing was kept and it starts from main;
  - what it would override: the drop, with its run, when and its reason, and the claim on main, with who made it;
  - the command with `--force` that does it, the alternative (`sdd release <slug>`, to re-plan it first), and that a session asks the user before running it.
- **With `--force`** the run takes the task through its lock (`take_owner`) without a release, and resumes it as in `dropped-task-work-kept-and-resumed`: worktree on the branch, prompt saying it is already claimed and resuming, the drop reason. Its `earlier` history is kept. The command prints what it takes over, as above, and the driver's notice says the task was forced, from which head, over which drop.
- **What was confirmed is what is taken**: the driver refuses the force, with a notice saying what changed, when at its pass the task's claim, the head to resume or its PR isn't what the command printed.
- **What `--force` doesn't override**: a task a going run works on, a lock `take_owner` doesn't get, a claim made since the drop, one a session made outside a run, one of a run on another machine or with no state here. The refusal says who has it, as today. Nor does it override what makes a resume wait for the user (`resume_point`: diverged heads, a checkout in the way) or prerequisites outside the run (`--allow-outside-prereqs`). On a task that needs no force it changes nothing.
- **A session never forces on its own initiative**: the `sdd-orchestrate` skill (step 4, and step 5 for a notice that names the command) and `orchestrating.md` ("Adding tasks", "Dropped tasks") say that it runs the command without the flag first, shows the user what that printed, and runs `--force` only once they say yes to that; being asked to resume the run or to add the tasks isn't that yes. The flag's `--help` says it too.
- An ended run started again by its name, over its stored tasks, doesn't fail for the ones it dropped: it leaves them out as today, and its notice names the `add <slug>` that shows what forcing them would do.
- A dropped task becomes retakeable when its task file or specs change on main after the drop (detected by commit, as `forward_changes` does), not only on release; this covers a task dropped before its claim. While main has the task unclaimed, released or never claimed, neither this nor an `add` needs the force.
- `--fresh` on `add`/`start`: archive the old head (`refs/sdd/attempts/<slug>/<n>`), then the worker starts from `origin/main`. `--from <ref>` on `add`/`start`: resume from that ref (e.g. a branch the user renamed `<slug>-dropped`). `--from local|remote` settles diverged heads. On a task still claimed they go with `--force`, and what the command prints names the start they choose.
- The CLI-side check `refuse_outside_prereqs_of_add` agrees with the driver on what `add` takes.
- `take_on_pr` keeps the `earlier` history of a dropped task, as the retake in `take` does.
- The drop notice of a claimed task with no PR names `sdd orchestrate add <slug>`, which shows what taking it back would do, next to `sdd release <slug>`, which re-plans it. `orchestrating.md` ("Adding tasks", "Dropped tasks", "A blocked run") and the spec ("A dropped task's work is kept, and its retake resumes it") describe the force.
- Tests:
  - `add` without `--force` of a dropped in-progress task with no PR fails, names the branch, head, commits, drop reason and claim, and leaves `control.json` as it was; the same for a `start` naming it, which creates no run;
  - with `--force` it is taken without a release and resumed with `earlier` kept, by the run that dropped it, by another one going, and by a new run;
  - a force whose branch head or claim changed before the driver's pass is refused, and so is one of a task a going run, another machine's run or a session has;
  - `add` of a task dropped before its claim after its task file changed on main is retaken without force;
  - `--fresh` leaves the archive ref and starts from main; `--from <ref>` resumes from it.

## Notes

- The code is in `ai-workflow/features/sdd/lib/sdd/orchestrate.py` (`Driver`) and `orchestrate_cli.py`. Driver side: `add` sends a task in progress to `adopt_one`, which refuses one without a PR (`no_single_pr`); `not_addable` already lets a dropped task that main has unclaimed be added again; `out_of_reach` gives the same refusal to `refuse_outside_prereqs` and `held_outside`; `retakeable` compares only prerequisites; `candidates` picks from `sdd ready`, so never a claimed task. CLI side: `cmd_add` (its check runs before the `control.json` request, so the refusal belongs there), `refuse_outside_prereqs_of_add.taken_on`, and the parsers of `add` and `start`, where `--allow-outside-prereqs` is the precedent for a flag a session only adds when the user asks.
- What the refusal prints is there already: `resume_point(slug, act=False)` gives the head and changes nothing, `ahead_of_main` its commits, the dropped record (`newest_record`, for another run's) its `final` and `kept`, and `claim_run` who claimed it. `take`, `archive`, `resume_on` and `resume_lines` do the resume.
- The request in `control.json` carries the claim and the head the command printed, for the driver to compare. No prompt for a y/N: sessions run commands with stdin closed, and one that waits for input stalls them; the refusal that prints the command is the step where the user is asked.
- A run "of this machine" is one whose state is here, as for `lock_left`: ADR `2026-11-25-runs-share-a-repo-through-git` has no run judge another machine's gone, and the force keeps that.
- A task a stopped run left in flight isn't dropped: `stopped-run-leaves-tasks-to-take-on` has any run take it on without a force. One with an open PR isn't either: `add` takes it on as it stands (`held-pr-dropped-on-transient-error`, done).
