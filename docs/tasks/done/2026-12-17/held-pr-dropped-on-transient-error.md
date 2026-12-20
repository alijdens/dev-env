---
title: A hold that landed is dropped when a git step after it fails transiently, and the dropped PR can't be sent back to the run
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-17T04:30:24-03:00 axel.lijdens@gmail.com 3986de run=axel-Precision-5570:all
---

## Goal

Two faults that together throw away a PR's progress:

1. **A transient failure after a hold landed drops the task.** A fix worker held its PR on a question, and the hold shipped to main. The `git fetch` right after the merge failed because another fetch moved `origin/main` at the same moment and git couldn't lock the ref. The step counted as failed, triage found nothing left to redo, and the task was dropped instead of held. A held PR goes on from where it was once its question is answered; a dropped one doesn't.
2. **A dropped task's PR can't be sent back to the run.** The drop's notice says to re-plan and `sdd release` the task, and that the run takes it again. After the release the run starts the task fresh: it won't start next to the earlier attempt's branch (`in_the_way`), so the user has to close the PR and delete the branch, losing the PR's review history and leaving the new worker to start over. The notice doesn't name `sdd orchestrate rework`, which continues a PR and takes a dropped task's, unless its last review round has no fix yet. (Corrected on 2026-12-20: this said `rework` refuses a dropped task as "in flight in run ...", but that check has left out the tasks a run let go since 2026-11-28, `16e76c3e`.)

The owner wants the PR to go on: a hold that landed is a hold, whatever fails after it, and a dropped PR can be sent back to the run going (owner, 2026-12-12).

Found on 2026-12-12 in the S.H.I.T. repo (`alijdens/shit`), run `all-11`, task `opencode-pairing-dialog`, PR #889 (+631 lines, with a live run):

```
- opencode-pairing-dialog: dropped: triage: the hold already landed (PR #892 merged, question `docs/questions/open/opencode-pairing-stray-enter.md` is on origin/main); only the `git fetch` after the merge failed, because another fetch moved `origin/main` at the same time and git couldn't lock the ref, and running it again would fail with "no uncommitted changes" since nothing is left to ship; PR #889 now waits on the owner's answer to that question; once it is re-planned, `sdd release opencode-pairing-dialog`: this run takes it again when it is ready, if it is still going, or a new run does
```

After the answer and `sdd release` (PR #905):

```
- opencode-pairing-dialog: waits for you: the branch opencode-pairing-dialog of an earlier attempt is still on origin: close its PR if it has one, then `git push origin --delete opencode-pairing-dialog`; this run takes it then, if it is still going (PR #889)
```

PR #889 was closed and its branch deleted, and the task got a note pointing the next worker at `pull/889/head`.

## Acceptance criteria

- A git step that fails transiently after a step's result landed (a fetch that can't lock a ref, a remote briefly out of reach) is retried before the step counts as failed.
- When triage finds that a hold landed and only a later step failed, the task is recorded as held on that question, as if nothing had failed: answering the question lets the run go on with the same PR.
- A PR whose task the going run dropped can be sent back to it: `rework` (or `add`) on such a task takes the PR on through the task's lock, from its branch, with the given findings as its next round, instead of refusing it or starting fresh.
- The drop's notice gives that command when the task has an open PR, not `sdd release`, which leads to a fresh start that wants the PR closed.
- Tests:
  - a hold that merged, followed by a fetch that fails once: the task is held, and an answer on main lets the run take the same PR on;
  - a task dropped with an open PR: `rework` on it while the run goes takes the PR on with the findings, and the run doesn't ask for the branch to be deleted.

## Notes

- The run's state for the case: `.git/sdd-orchestrate/all-11/` in the S.H.I.T. repo (`status.json`, `agents/opencode-pairing-dialog-triage-1.jsonl`).
- Related: `stopped-run-leaves-tasks-to-take-on`, where a stopped run's tasks also can't be taken on again.
