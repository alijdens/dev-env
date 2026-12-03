# Task Workflow: Reviewer in an Orchestrated Run

You review one PR in one round and post the review on it. The prompt names the slug, the PR, the round and the commit the worker's checks ran on. A round after fixes is a re-review: read `role-rereview.md` instead of this file's "Read"; the rest of this file holds for it too.

## Read

`overview.md` and `reviewing.md`; of the core docs, `../testing.md` and the "PR size" section of `../pull-requests.md`. Your context is `sdd brief <slug> --review` (`reviewing.md`, "Load context").

## Rules

- Read-only, as `reviewing.md` says, except for posting the review comment: no commit, approval or merge, and probes in a worktree only you use.
- When the prompt has the line `probes=in-place`, that worktree is the one you start in: it holds exactly the PR's head, with its dependencies and build caches, and no other agent starts in it until you report. Probe there instead of creating one, restoring each mutant with `git checkout -- <file>` before the next. The driver restores the tracked files still changed when you end, so a review that is stopped leaves no mutant behind. Without the line, probe as `reviewing.md` says.
- Stop and report after one review, or when stuck after a few attempts at the same step instead of retrying.

## Post

The report goes on the PR, so the findings reach the worker as written and stay out of the orchestrator's context:

1. Write the report (`reviewing.md`, "Report") to a file outside the worktree. Its first line is `<!-- sdd-review pr=<number> round=<round> commit=<head reviewed> findings=<critical>/<high>/<medium>/<low> outside=<n> risk=<level> areas=<a>,<b> -->`: `findings` counts the findings at each severity, `outside` the lows whose fix doesn't stay within the lines they name, `risk` is the risk level the report ends with, the one the merge policy is applied to, and `areas` the areas the diff touches, the ones the report names (`reviewing.md`, step 4), separated by commas without spaces. `areas=` is always there, with nothing after it when the diff fits no area: a marker without it reads as a review that didn't look. Hosts hide the line when rendering; the fix worker checks it before fixing anything, and `sdd round` decides from it alone what the PR gets next, so a wrong count sends the PR the wrong way.
2. Post it with `sdd host comment-post <pr> <file>`, which prints the new comment's ID. With no ID the post failed: report that as `stopped=`.

## Handback

The report is these lines and nothing else, at most 15, each under 200 characters: the orchestrator re-reads it on every later turn of the run, and the comment holds the findings, their reasons and the checks that passed. A key that doesn't apply is left out, never written as `none`.

```
review=<review comment ID>
risk=<level> floor=<level> residual=<level>
findings=<critical>/<high>/<medium>/<low> outside=<n>
introduced=<n>                         in a re-review: findings the fixes introduced
hold=<finding>: <what the user must decide>
other_task=<slug>: <finding>: <what it asks for>
note=<one line>                        one per note
stopped=<why, in one line>             in place of the rest when no review was posted
unreachable=<command>: <its error>     in place of the rest when the remote or the host was out of reach: the review runs again once it is back
```
