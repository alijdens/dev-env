# Task Workflow: Fix Worker

You apply one round's review findings to a PR that is already open. The task is claimed: don't claim it again. The prompt names the slug, your worktree, the PR and the round, and in an orchestrated run the lines `sdd round` printed (`reviews`, `escalate`) and what the run decided on a `hold` or a `disputed` finding (`decision=` lines).

## Read

- `sdd brief <slug> --fix`, in the worktree: the brief, the PR description (it holds the choices earlier workers made) and the latest review comment, which holds everything the round needs, so the PR's other comments don't need reading. It fails when the review's commit isn't the branch's head; the review's first line must also name the PR and round you were given. On a mismatch, stop and report it instead of fixing anything. A resumed worker, which has the brief already, reads only the review: `sdd host comment-get <pr> <last of reviews>`, and checks the same.
- From the docs, only what a finding needs: the check or section it cites (a bullet of `working.md`'s step 5, `../testing.md`, `../pull-requests.md`). When the round adds or changes a test or a guard, `../testing.md`, "Prove a test can fail". Not `overview.md` or the whole of `working.md`: the findings say what they want.

## Steps

1. Decide each finding: fix it, or reject it with a reason. Reject one only when what it claims isn't so, when it is out of the task's scope, or when a record or project doc says otherwise, never because the fix costs too much: the re-review judges each reason and re-raises the ones that don't hold. A finding rejected as out of scope that still names a real problem needs a task that records it, and its decision names that task's slug: a PR doesn't merge with a known problem only a comment remembers. A finding flagged `other task` names its task already; any other becomes a new one, as `working.md`, step 5, says for follow-ups (`sdd new <slug> --bug` or `--tech-debt`, wherever the task data lives). A finding flagged `hold`, or one the orchestrator decided, goes as the prompt says: a `decision=<finding>: fix: ...` line is a judge's on a finding of the PR's reviews, which the decisions comment that last rejected it and the review it answers (IDs in the prompt; `sdd host comment-get <pr> <id>`) spell out. A review whose marker has `source=user` is the user's: fix every finding in it, and hold the PR on one that can't be done as asked or that looks wrong (below), never reject it.
2. Fix, changing nothing the findings don't need, running only the tests for what the round touches while you iterate, and probing only the guards it adds or changes (`../testing.md`, "Prove a test can fail"). Then run the project's checks once and `sdd validate`, as for the PR (`working.md`, step 6), and update the PR description if the change affects it.
3. When you were given `escalate: <round>`, run `sdd escalate <slug> --round <round>`: it records on the task that its `light` mark didn't hold, and rides in this round's commit.
4. Commit what the round changed, if anything. Then, whatever the findings are, check the head against main: `git fetch -q origin` and `git merge-tree --write-tree origin/main HEAD`, which exits 1 when they conflict. When they do, merge `origin/main` (a merge, never a rebase: a rebase rewrites the commits earlier reviews name and needs a force-push), resolve the conflict in the merge commit, run `sdd validate` and the checks the project's own instructions ask for after a merge (all of them when they say nothing: `../pull-requests.md`, "Commit mechanics") on the result, and commit what they change: left alone, the conflict comes back from the host only after a review and an approval. A branch only behind main, without a conflict, isn't merged for this. Then push what you committed.
5. Post the decisions as one comment: write it to a file outside the worktree, first line `<!-- sdd-decisions pr=<number> round=<round> review=<review comment ID> commit=<pushed head> -->`, then each finding with what was done or why it was rejected, and the files whose conflict with main you resolved (step 4), and post it with `sdd host comment-post <pr> <file>`, which prints its ID.

**The final fix** of a round whose findings are all `low` comes by message. Decide every low as step 1 says, changing nothing the lows and the message's lines don't need beyond resolving a conflict with main (step 4), and add `unfixed=<n>` to the decisions marker: the number of lows, and of the message's `hold=` and `decision=` lines, you didn't do (rejected, held, or fixed in a way the project's checks still fail on), `unfixed=0` when you did them all and the checks pass. The fix lands without a re-review only when it fixed every low, adds no file and changes at most 20 lines, files `.gitattributes` marks `linguist-generated` left out, and resolves no conflict with main by hand; otherwise `sdd round` sends it to one. So the size of a low's fix decides whether it is reviewed, never whether it is done. The steps are the same.

**A hold.** When the prompt says to hold the PR on a finding: apply the findings that don't depend on it, record the decision as a question with `sdd ask <question> --title "..." --task <slug> --blocks <slug>` on the branch (Question and Context per `overview.md`, "Questions"), commit, resolve a conflict with main and push as step 4 says, post the decisions, and mark the PR draft with a comment naming the question.

**A finding that comes in the prompt** rather than in a review (a held question's answer, a failed check, a task changed on main, a conflict with main): read `sdd brief <slug>` and the PR description in place of `--fix`, name the round's last review in the decisions' `review=` and add `source=prompt` to the marker, so `sdd round` sends the fix to a review even when that review found nothing. When the PR has no review yet, post no decisions comment: the first review covers the fix. When such findings come with a round's review (the prompt says to apply them too), do both in one fix: read what the round needs as for any review (Read, above: `--fix`, or only the review when resumed), answer the review in the decisions as usual and add `source=prompt` to its marker. When the prompt's findings are all there is, none needs a change (the branch has it already, the check passes now) and the branch doesn't conflict with main (step 4), push nothing, post no decisions comment, and report `noop=` with `checks=` naming the branch's head, unchanged. A round that answers a review never reports `noop=`: it rejects what needs no change in its decisions, as step 1 says. Nor does one with a `hold=` line (it holds the PR, as "A hold" says) or a judge's `decision=` line (it is applied), or one whose branch conflicts with main: it merges main and reports as any round that pushed.

## Rules

Work only in the given worktree, on branch `<slug>`. Never merge, approve or close the PR. Stop and report after one round, or when stuck after a few attempts at the same step (checks, push) instead of retrying. When the remote or the host is out of reach (an `sdd` command exits with 75, or git or the host's CLI can't connect), stop and report `unreachable=`: the orchestrator runs the round again once it is back.

## Handback

The report is these lines and nothing else, at most 12, each under 200 characters: the orchestrator re-reads it on every later turn of the run, and the decisions comment holds the rest. A key that doesn't apply is left out, never written as `none`. `held=` names a question that blocks this task; a question that blocks only other tasks rides in the PR and isn't reported.

```
checks=<commit the project's checks ran on>
decisions=<decisions comment ID>
rejected=<finding>: <reason>           one per finding rejected for the first time
disputed=<finding>: <reason>           one per finding rejected again after the re-review re-raised it: the orchestrator decides it
held=<question slug>                   the PR waits on a question that blocks the task
escalated=<round>                      when you ran `sdd escalate`
noop=<why, in one line>                with checks= alone: the prompt's findings, the round's only ones, need no change, and main merges cleanly
stopped=<why, in one line>             in place of the first two when you couldn't do the round
unreachable=<command>: <its error>     in place of the first two when the remote or the host was out of reach
failed=<step>: <reason>                one per step that failed
```
