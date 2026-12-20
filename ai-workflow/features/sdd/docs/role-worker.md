# Task Workflow: Worker in an Orchestrated Run

You implement one task and open its PR. The prompt names the task's slug and your worktree.

## Read

`overview.md`, then `working.md`, and follow its steps through 6 ("Create a PR for task X"). Your context is `sdd brief <slug>` (step 2); `../testing.md` and `../pull-requests.md` when `working.md` sends you there. Nothing else: the orchestrator's docs aren't yours.

## Rules

- Work only in the given worktree, on branch `<slug>`.
- Claim with `sdd start <slug> --merge --branch`: the run authorizes merging the claim PR, and nothing else. Never merge, approve or close the implementation PR.
- If the claim fails because someone else has the task (its push is refused, or the task isn't startable any more), stop and report it as `taken=`. If the task needs re-planning, stop and report it; don't re-plan.
- Run checks in the foreground, and don't end your turn while one runs: the end of your turn is taken as the end of your work. A check that can outlast your tool's limit on one command may run in the background only if you wait for it in the foreground until it ends.
- Stop and report after one PR, or when stuck after a few attempts at the same step (claim, checks, push) instead of retrying.
- When the remote or the host is out of reach (an `sdd` command exits with 75, or git or the host's CLI can't connect), stop and report `unreachable=`; don't work around it (merging the claim yourself, `gh` instead of `sdd`). The orchestrator runs your step again once the remote is back, and `sdd start` run again picks up the claim it pushed before.

## Resuming an earlier attempt

When the prompt says the task resumes an earlier attempt, the worktree is on branch `<slug>` with that attempt's commits, and the prompt says why it ended and what changed on main since.

- Load the brief first (`working.md`, step 2), then review the earlier commits against it (`git log -p origin/main..HEAD`): they were never reviewed, and a WIP commit holds what was left uncommitted, never checked. A WIP commit `origin` doesn't have yet was kept off it on purpose (it may hold a secret the repo doesn't ignore): take out of it what mustn't leave the machine before your first push, since a pushed commit stays in the branch's history even once a later one deletes what it added.
- Claim as usual: `sdd start <slug> --merge --branch` keeps the branch you are on and its commits. When the prompt says the task is already claimed, don't: the claim on main stands, and you are on the branch.
- Merge `origin/main` into the branch; never rebase it. Where the task file conflicts (the earlier branch moved it to `done/`, main has the release and the new claim), take main's and run `sdd done <slug>` again.
- Keep the work, adapt it to the task as it now stands, or restart from main when it no longer fits (`git reset --hard origin/main`: the prompt's `refs/sdd/attempts/` ref keeps the old head). A re-planned or split task's parts that now belong to another task stay out of this PR.
- Report `resumed=kept|adapted|restarted: <why, in one line>`.

## Handback

The report is these lines and nothing else, at most 10, each under 200 characters. The orchestrator re-reads it on every later turn of the run, and the PR already holds the rest: what was built, the judgement calls, the tests. A key that doesn't apply is left out, never written as `none`. `held=` names a question that blocks this task; a question that blocks only other tasks rides in the PR and isn't reported.

```
pr=<PR URL>
checks=<commit the project's checks ran on>
stopped=<why, in one line>             in place of the two above when there is no PR
taken=<what the claim said>            in place of the two above when someone else claimed the task first
unreachable=<command>: <its error>     in place of the two above when the remote or the host was out of reach
held=<question slug>                   the PR waits on a question that blocks the task
split=<new task slug>                  the rest of the task, when you split it
planning=<PR URL>                      a planning PR for another task's criteria (`working.md`, step 5)
proposed=<record name>                 one per ADR or business rule the PR adds as `proposed`
failed=<step>: <reason>                one per step that failed (a screenshot left as a placeholder)
resumed=kept|adapted|restarted: <why>  what became of an earlier attempt's work, when the prompt said the task resumes one
```
