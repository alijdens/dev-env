---
title: Orchestrated runs
areas: [sdd/orchestrate]
arch: [2026-11-28-a-deterministic-driver-runs-orchestration, 2026-11-25-runs-share-a-repo-through-git, 2026-11-23-agents-get-role-files-and-report-in-lines, 2026-12-01-run-settings-default-per-repo-chosen-per-run]
rules: [2026-10-31-the-user-owns-the-decisions]
---

# Orchestrated runs

## Summary

An orchestrated run takes ready tasks end to end with agents (claim, implement, review, fix, approve, merge by policy) while the user is elsewhere, and pings them only for what needs them: a held PR, a target paused on a re-plan, a run stuck or ended. The user chooses each run's scope (tasks or targets) and policy (merge by risk, approval, concurrency, models); the run applies the plan and doesn't change it. The how-to is `orchestrating.md`; how it is built is in the ADRs this spec links.

## A run applies the plan; the user changes it

What the user changes mid-run (a task's criteria, an answer) goes to main before the worker hears of it, and the driver forwards it to the task's next fix worker, unless the task's branch already has it. A change that adds a prerequisite or splits a task is re-planning: the task leaves the run and is reported. A worker never writes a changed definition into its own task file inside its PR.

Why: a planning session elsewhere must see the same task the worker builds, and a definition changed inside an implementation PR is invisible until it merges (2026-10-29: a PR changed a port another task implements, and that task's plan was fixed only after the merge). A change the branch already has leaves a fix worker nothing to do (2026-12-07: a spec change merged just before a claim was sent to the task as a fix twice, and the task was dropped).

## A run's scope is the user's, grown only by their command

A run's task set is the user's: given at its start (named tasks, every startable task, or a target's closure, which follows re-planning of that target), and grown while it runs only by their `sdd orchestrate add`, which takes tasks in as the start command would have. Tasks planning adds to main during the run don't join it by themselves, so a run still ends; a session adds tasks only when the user asks, never to keep a run going. A run takes on only PRs of its own tasks, and applies to them the merge policy the user gave it. It exists while it has work to do: it ends only when every task in it is done, or when the user stops it. One that nothing of its own can move before that (no agent running, no PR it is taking on) is blocked, whatever holds its tasks: prerequisites outside it, a question, `needs`, someone else who has them, the user they were left to or who re-plans a dropped one, or a spent budget, which stops new picks and doesn't end the run. A blocked run stays, keeps reading main, and takes each task once what holds it moves. It tells the session watching it, with what holds each task, once it is blocked and again after every 30 minutes with nothing started or merged, so a task nothing will ever start doesn't keep a run going unseen. The report of a run the user stopped says which of its tasks never started and what holds each. Started again under its name once ended, a run goes on over the same scope with the same settings, the flags given replacing them, and takes on the PRs it left unfinished once nothing holds them, and those it left to the user that the new start names, while their claim and lock are still its own. What its earlier start did with a task it let go stays on record, so the run isn't reported as having no state of it. A task the user names (a task given, a target wherever it comes from, an add) runs whatever its `needs`: naming it is the user saying they'll provide what it needs. A task the run skips for its `needs` while a target waits on it is reported with the command that names it. A run doesn't take a task it can't finish on its own: a start or an add whose tasks wait on a prerequisite the run won't work on (out of its scope, skipped for its `needs`, or in progress where the run leaves it to whoever has it or can't take on the PR an ended run left) fails in the user's terminal, saying what starts each, unless the user allows it with `--allow-outside-prereqs`, and the run then waits for that prerequisite.

Why: a parallel planning session kept adding tasks, so a run over "the ready tasks" never ended (2026-10-31); yet a task the user planned mid-run had to wait for the run to end or for another run. A run over 30 tasks with `--merge all` merged two PRs of another run started with `--merge none` (2026-11-27). Run `today-follow-ups` (`--merge all --approve no`, 19 tasks), started again by its name once two held questions were answered, came back with `merge=none`, `approve=yes` and every ready task, and its report was deleted (2026-12-09). Run `unseen-beside-doc` never picked its target `circle-hover-preview`, marked `needs: [user]`, no notice said why, and `wait` never returned (2026-12-10). A run given a task behind a prerequisite it wouldn't do started anyway and said so only in its end report ("never started: waits on …"), often hours after the user could have named it. A run started with `--allow-outside-prereqs` on two tasks waiting on bugs another run (`all-11`) held or had queued ended on its first pass having done nothing, though the refusal had offered the flag as the way to wait for them (2026-12-12). Run `all-10`, stopped with two PRs in flight and started again by its name over them, forgot both: every run then refused them as claimed by a run "which has no state on this machine", and they sat unreviewed (2026-12-11).

## A task an ended run left in progress is the next covering run's

A task whose run on this machine ended, or whose driver isn't running, belongs to no run: the next run that covers it takes its PR on once nothing holds it (an open question, a lock another run holds, a worktree with unpushed work), through the task's lock. A run over every task covers these tasks too, though not those of a run still going here, and so does one the user adds such a task to. The answer to a held PR's question is looked for on every refresh, so one that lands mid-run is taken up. A PR the run waits to take on only for a slot (its own or another run's held on a question now answered, one an ended run left, one the user added) takes the next slot that frees ahead of any new pick. A lock left by a gone run here is taken over, and that run, if resumed, gives the task up as taken; the worktree it left is reused when it holds exactly the PR's head, and replaced otherwise unless it has work that isn't pushed.

Why: run `all-4` ended with two PRs held on questions; once both were answered, run `all-6`, over every task, reported them as "in progress outside any run on this machine" and left them, `add` included, and the fix agents started by hand found their branches checked out in `all-4`'s worktrees (2026-12-08). A run at concurrency 2 with 8 ready tasks queued refilled every freed slot with a new pick in the pass that freed it, so two PRs whose questions were answered got no fix worker for over 1h40m (2026-12-11).

## A claim names its run

A claim a run's worker makes names that run, and the lock of a PR names the run that took it on, so a task in progress on main can be traced to the run that has it, and an orphaned claim told from one a live run works on. What is said of that run is only what this machine can know from its state here: a run with no state here, or on another machine, isn't called ended. The report decides nothing: who takes a task on is still its lock's and its claim's. For each orphaned one it names a command that takes it on as it stands, never one that would refuse it.

Why: after a restart on 2026-12-09, three tasks were "in progress outside any run on this machine" with nothing naming the run that had them, and one of them, approved by a run that was then stopped, waited on the user without anything saying so.

## A dropped task's work is kept, and its retake resumes it

A drop doesn't mean the work is wrong: what an attempt did, committed or not, stays in git on the task's branch (pushed as the run's settings say, but for an open PR's branch, where what goes on the PR is the user's to settle), and any later pick of the task resumes from it, with main merged in, rather than start next to it or wait for the user to clear it. The head it resumes from is archived first, so starting over, the worker's or the user's choice, never deletes the earlier work. Only what can't be told apart without the user waits for them: local and pushed heads that diverged, a checkout in the way or left in a conflict, uncommitted work behind the pushed head.

A dropped task that is still claimed and has no PR is taken back without a release only by the user's force, on `add` or `start`: it overrides the drop and the claim, so the command without it says what it would take over and override, and the run refuses the force when that changed. It never takes what someone else has: a going run's task, a lock, a claim made since the drop, one made outside a run or by a run this machine can't judge. The user can also name where the work starts, from main or from a ref. A dropped task main has unclaimed needs no force, and is taken again once its file, specs or prerequisites change there.

Why: in turnos run `all-3` (2026-12-16), 12 of 17 drops were checks broken by main or by machine load and 2 were false stalls, many with their implementation done (28 and 30 files in two of them); each retake started over from main, after the user had to save or delete the leftovers by hand. Those still claimed could only be put back through a release PR (again in run `reading-writing-feedback`, 2026-12-19, dropped by the account's usage limit).

## Merges go by the review's risk

The merge policy says up to which risk a reviewed PR merges unattended; above it, the PR is approved and left to the user. So is a PR in an area the user reviews, whatever its risk (spec `merge-review-areas`). What has to pass before a PR lands is the repo's (`2026-11-25-how-a-pr-lands-is-the-repos`). A PR that adds a proposed record may merge, but the report lists it as awaiting acceptance.

What merges is what was reviewed: a merge the host is waiting on is withdrawn when the branch moves, and when the run drops the task or leaves it to the user, except a stopped run's, which is theirs to watch. A withdrawal the host is out of reach for is tried again, and the run doesn't end before it gets through. A commit pushed between the run's looks at the branch can still land.

## A fix round resolves a conflict with main it finds

Every fix round, whatever its findings, merges main when the branch conflicts with it and resolves the conflict, and the re-review reviews that resolution. A branch only behind main isn't merged for this.

Why: on 2026-12-07 (run `all-4`), a PR conflicted with main after another task's PR landed; the two fix agents sent to it for a spec change saw the conflict and left it, as their findings didn't need it, so the run learned of it only when the host turned the merge back, one fix round and one re-review later.

## A PR's progress outlives a failed step

A hold whose question reached main is a hold, whatever fails after it, and one that didn't get there is tried again before the PR goes on: a PR never goes on past a question that blocks it. A dropped task with an open PR goes on with that PR when the user sends it back or adds it, with what no agent had applied yet, and its next fix worker is told why it was dropped; it isn't released and started over. What the user sends back with a PR whose last review no fix answered yet joins that review's findings, so neither hides the other. What was pending (a hold not on main yet, findings not applied, the report of an agent that ended after its driver had stopped) is in the state of the runs on this machine, so any run here that takes the PR on gets it. A run on another machine can't: it goes by what the PR and main say.

Why: on 2026-12-12 (run `all-11`), a hold merged and the fetch after it lost a ref's lock to another fetch. The task was dropped, and its notice's `sdd release` led to a fresh start that wanted PR #889 closed, with its review history and +631 lines.

## Limits

At most five rounds with findings open per PR and two merges the host turned back, then the PR goes to the user. A network failure is retried with backoff, and past that the run starts nothing until the remote is back, without counting it against the task. A fix round that finds the findings in its prompt need no change ends the round, and isn't a failed attempt. A stall is an agent doing nothing, not one waiting on a command it started, which only a much longer limit stops; the second try of a step goes on from the first's work and is told why it ended.

Why: on 2026-12-07 (run `all-4`), two fix agents each found that a "task changed on main" round for a change the branch already had needed nothing, and two such stops dropped the task, blocking five dependents. On 2026-12-16 (run `all-3`), three tasks with their work done were dropped as stalled while their workers waited on a check suite queued behind other runs' suites.
