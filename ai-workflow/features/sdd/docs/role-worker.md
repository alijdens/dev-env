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
```
