# Task Workflow: Orchestrating Tasks

The orchestrator takes ready tasks through claim, implementation, review and fixes using sub-agents, and merges the PRs its merge policy allows. It coordinates and decides; it doesn't implement or review itself. If the tool can't spawn sub-agents, stop and say so.

## Inputs

- **Concurrency** (default 1): how many tasks are in flight at once. Each in-flight task has at most one agent running at a time (its worker or its reviewer), so this also caps the number of agents.
- **Merge policy** (default `none`): which implementation PRs the orchestrator merges, by the risk the reviewer rated:
  - `none`: merge nothing, leave the PRs to the user.
  - `low`, `medium`, `high`: merge PRs rated up to that level.
  - `all`: merge anything, critical included.
- **Approve** (default `yes`): `approve=no` skips step 4; the PRs are marked ready for review but not approved.
- **Tasks** (optional): limit the run to these slugs (and only start them once they're ready). Otherwise, the run's task set is every task on main when the run starts, plus the tasks this run's own merges make ready, including the rest of a task a worker split (`working.md`). Tasks that others add to main during the run are not started: a planning session running in parallel would otherwise keep the run going indefinitely. They go in the report for the next run.
- **Target** (optional): one task to reach as soon as possible. The run's task set is the target plus every unfinished task it waits on, transitively; the run ends once the target is done or nothing in that set can start (e.g. the target is already in progress outside the run). It takes the place of Tasks: if the user gives both, ask which one they meant.
- **Budget** (optional): a number of tasks or a duration. Once reached, no new task starts and in-flight ones finish.

When the user changes the inputs mid-run, restate the new reading in one line and wait for the answer before acting on it: a misread merge policy or a skipped step is cheap to confirm and expensive to undo. "Stop" means: pick no new task, let in-flight PRs finish their current round, then report. "Stop now" means: also stop the running agents, leave their branches pushed, and report where each task stands.

Invoking the orchestrator authorizes merging every claim PR, whatever the policy (they only move a task file), merging the implementation PRs its policy allows, shipping planning changes it is told to make (scope changes, held questions, below), and creating the worktrees below. It never authorizes bypassing branch protection (no `--admin`) or merging a PR whose checks fail.

## Setup

`sdd root` must succeed. Keep the user's working copy untouched: give the orchestrator its own worktree at `origin/main` (e.g. `../<repo>-worktrees/orchestrator`) and refresh it with `git fetch -q` and a reset to `origin/main` before every pick, so `sdd ready` sees what main sees. Record the commit main was at when the run started: the report reads the questions raised since then from it.

With a target, flag early what only the user can clear, so the run isn't stuck on it later. Before the first pick, if the stderr of `sdd ready --for <target>` names anything besides the run's own in-flight tasks, tell the user in one line, with each item and what it waits for: a notice ("Asking the user"). Repeat it on a refresh only when that list changes.

On every refresh, before resetting, diff the in-flight tasks' files and the specs they link between the old and new `origin/main` (`git diff <old> <new> -- <data root>/tasks/in-progress/ <data root>/specs/`). A planning session may have merged a change to a task, or to the feature spec, that a worker is implementing: forward the new definition to that worker as a scope change (below), so its PR is reviewed against it. A task that was removed or moved out of `in-progress` by someone else is dropped from the run and reported.
## Loop

While a slot is free and a task in the set is ready, start one; when nothing is in flight and nothing can be started, stop. Every dispatch follows `dispatch.md`; the role files it names hold each agent's reading, rules and report, so no prompt repeats them.

1. **Pick** a ready task that isn't in flight. `sdd ready` lists them with the number of tasks waiting behind each, most first: take the first one not in flight. With a target, use `sdd ready --for <target>` instead: it lists only the target and the tasks it waits on, longest chain to the target first, since the target can't start until every chain is done; its stderr names what holds the target up that finishing ready tasks won't free (open questions, `needs`, unknown prerequisites, tasks in progress, which include the run's own in-flight ones). If `sdd ready` reports a dependency cycle, don't fix it: report it. It already leaves out tasks blocked by an open question; never answer a question to free one up, and don't ask the user mid-run: the questions go in the final report (a held PR gets a one-line notice, see "Held PRs"). Skip tasks whose `needs` column isn't empty (a credential, the user's go-ahead) unless the user named them in the inputs, and report them.
2. **Work.** Create a worktree for it at `origin/main` (e.g. `../<repo>-worktrees/<slug>`) and start its worker. If its claim fails or the task needs re-planning, drop the task and report it; don't re-plan.
3. **Review and fix.** From the worker's report on, `sdd round <slug>` says what comes next, from the PR's comment markers. A **round** is one review and the fix that follows it; the first review opens round 1. The reasons behind what it prints:
   - A fresh reviewer each round isn't anchored on the worker's reasoning or its own earlier rounds.
   - A fix goes to a new worker, not the one that built the PR: a resumed worker re-reads its whole session on every turn, so even a one-line fix costs what that session weighs.
   - A round with only `low` findings ends the loop: the lows whose fix stays within the lines they name (a test, a doc line, a guard) go as one last fix without a re-review, the others are skipped. It goes to the worker that made the last commit: a few turns cost less than a new worker loading the task, and the one that wrote the code is the least likely to break it in a fix nobody reviews. It is the only fix that lands unreviewed: name its review comment in the report.
   - Findings stay off the orchestrator's context, which each later turn re-reads: the fix worker reads them from the PR and rejects what it can with a reason, and the re-review judges the reasons. Act only on what a report flags. A `hold` is the user's (below): the next fix worker holds the PR on it. An `other_task` line goes, with the comment's ID, to that task's worker, or to the report. A `disputed` finding (rejected again after the re-review re-raised it) you read with both reasons and decide, finally: the decision goes to the next worker if the finding stands and to the reviewer either way.
   - Whatever reaches a worker after its PR is open (a scope change, a held question's answer, a failed check) goes by message to a worker still running, and otherwise to a new fix worker.
4. **Approve.** Once `sdd round` says `approve`, mark the PR ready for review and, unless `approve=no`, approve it (`gh pr review --approve`). Approving is best effort: GitHub refuses self-approval unless the account is allowed to, so on failure note it and carry on.
5. **Merge** if the policy allows the PR's risk: wait for its checks, then `gh pr merge`. If the checks fail, send the failure to a fix worker as a finding. If GitHub refuses the merge (missing approval, branch protection), leave the PR for the user. When the data lives in a separate repo or in local mode, the merged PR didn't move the task: run `sdd done <slug>` yourself right after merging (it opens a PR in the data repo, which you merge like a claim PR; in local mode it just moves the file), or dependents never become ready. Remove the worktree once the PR is merged or handed over.

Merging a PR can make others conflict with main: a fix worker merges `origin/main` into the branch, and the PR is reviewed again if resolving the conflicts changed code. Tasks depending on an unmerged PR stay blocked; work on other ready tasks meanwhile. Some collisions aren't git conflicts: two PRs allocating from one shared sequence (migration numbers, enum values, port numbers) both apply cleanly and break at runtime. When a project review check names such a sequence, merge those PRs in allocation order and have the worker renumber in that merge.

### Models

- Reviewers run on the run's default model: the review is what lets a PR merge unattended, so it is not where to save.
- A task planned as very simple (`worker: light`, `sdd ready`'s `worker` column) gets its worker on a cheaper model. When its review has a finding above `low`, the mark didn't hold: the fixes go to the default model, and the first runs `sdd escalate`, so the report can say whether the mark pays off. The final all-low fix keeps the model of the worker it goes to.
- From round 4 on, worker and reviewer run on a more capable model: a PR still open after three rounds is harder than the model it had.

## The orchestrator's context

Every turn re-reads the orchestrator's whole context, so whatever enters it costs again until the run ends:

- Fetch quietly (`git fetch -q`): a plain fetch lists every ref it updated.
- A question from the user that needs code read goes to a fresh search sub-agent that returns the conclusion, where the tool has one.
- Keep no notes file: a turn spent only on notes re-reads the whole context. Reviews, decisions and rounds are on the PRs (`sdd round` prints the comment IDs); task, PR and worktree states come from `sdd list`, `gh pr list` and `git worktree list`.

## What the orchestrator doesn't decide

The orchestrator applies the plan; it doesn't change it. Three things are the user's, whatever the merge policy says:

- **A finding that changes an accepted decision**, breaks a principle, or shows a criterion the code can't meet. It isn't resolved by picking a side, by "keep the behaviour and add a proposed ADR", by adding an exception to the record, or by rewording the criterion.
- **A decision a worker added.** An implementation PR that adds a `proposed` ADR or business rule carries a decision the user hasn't seen: it may merge under the policy, but the report lists every such record under "decisions awaiting acceptance". One that supersedes an accepted record, or changes what one says, is a hold (below).
- **Facts not in the plan.** Context added to a worker's prompt is quoted from the task, its ADRs, business rules, specs or questions, with the source named. What the orchestrator can't source that way isn't sent as context; if the worker needs it, it's a question.

**Asking the user.** Only a question that blocks the run (nothing in flight can move until it's answered) is asked with the tool's blocking question, and a push notification goes with it if the tool can send one. Everything else isn't asked: a notice, a held PR, or a decision the run can wait on while other tasks move goes to the tool's list of pending items, if it keeps one, with the options in its context, and the run continues. An item is resolved once the user answers it.

### Held PRs

When one of the above comes up on a PR that already exists, the run holds it instead of guessing or discarding the work:

1. The fix worker holds the PR on a question that blocks the task (`role-fix.md`, "A hold").
2. The orchestrator ships the question file to main (`sdd ship --title "Hold <slug>: <question>" --merge`), so `sdd blockers` and the decisions band show it while the PR waits. The task stays `in-progress`.
3. The slot is freed, and the user gets a one-line notice that the PR is held and on what.
4. When the question is answered on main (checked on each refresh, and at the start of a later run from `sdd blockers`' held rows), a fix worker gets the answer verbatim, and the loop continues at step 3.

## Scope changes during a run

When the user changes what an in-flight task must deliver, the change goes to main before the worker hears of it, so a planning session elsewhere sees the same task the worker is building. Edit the task file (acceptance criteria, Notes) in the orchestrator's worktree and ship it with `sdd ship --title "..." --merge`, then tell the worker to fetch and implement against the updated task. Never put the change only in the worker's prompt, and the worker must not write it into the task file inside its implementation PR: that PR carries the task's move to done, not its definition. A change big enough to split the task or add dependencies is re-planning: drop the task from the run and report it.

A planning PR a worker reports (`planning=`: another task's criteria it had to change, `working.md`, step 5) is the orchestrator's to merge.

In local mode, claims are plain file moves; the rest is the same, but the merge policy usually can't apply to repos you don't own.

## Limits

Sub-agents can stall or loop, so every one of them runs under a bound, and reaching a bound is a reportable outcome, not a reason to try harder:

- One PR, one review or one fix round per agent, and a report when stuck on a step (the role files).
- A time bound as well as an attempt bound: a worker whose worktree hasn't changed (no new commit, no modified file) for 30 minutes, or a reviewer silent that long, is taken as stalled, typically on a command waiting for input. Stop it; it counts as a failed attempt under the next rule.
- At most 5 rounds with findings still open per PR (`sdd round` then prints `stop`) and 2 rounds of merging `origin/main` into the branch per PR; past that, hand the PR to the user as is.
- If a sub-agent returns without a usable report (without the first key of its role file's report, or with an error), or was stopped as stalled, retry it once with the same prompt; on a second failure drop the task and report it.
- A run ends when its task set is exhausted or its budget is reached; in-flight tasks finish either way.

## Report

At the end, one row per task: PR link, risk, final state (merged, held and on which question, ready for the user, blocked and why, dropped and why), rejected findings with their reason (from the workers' reports), and steps that failed (e.g. approval refused, a screenshot left as a placeholder, with the reason the worker gave). Then: the reviews' notes for whoever plans next; proposed ADRs and business rules the merged PRs added (decisions awaiting acceptance); tasks skipped for their `needs`; tasks that appeared on main during the run; the tasks still waiting on unmerged PRs; with a target, whether it was reached and, if not, what `sdd ready --for <target>` says still holds it up besides the run's own PRs; any dependency cycle `sdd ready` reported; the summary line of `sdd escalations`, which tells whether light marks pay off. Finally the open questions: first `sdd blockers`, the ones that alone keep a task from starting or hold a built PR, with the work waiting behind each; then the rest from `sdd questions --since <start commit>`, the questions raised during the run, each with the tasks it blocks, so the user can answer them before the next run.
