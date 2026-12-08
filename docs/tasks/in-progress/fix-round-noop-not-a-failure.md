---
title: A fix round whose prompt findings need no change ends the round, not as a failed attempt
areas: [sdd/orchestrate]
after: []
arch: [2026-11-23-agents-get-role-files-and-report-in-lines]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-08T14:50:45-03:00 axel.lijdens@gmail.com cdcdef
---

## Goal

A fix agent that finds the findings in its prompt need no change can say so, and the run takes that as the round done instead of a failed attempt. Today the fix role's only report for "nothing was pushed" is `stopped=`, and the driver counts a `stopped=` without `checks=` as a failed attempt: two of them drop the task, even when the agent was right that there was nothing to do.

Seen on 2026-12-07, run `all-4`: task `app-header` got a "task changed on main" round for a spec change its branch already had (the cause of that is `main-change-already-on-branch-not-forwarded`). Both fix agents correctly found nothing to implement, reported `stopped=`, and the task was dropped with "the fix agent stopped: ... Nothing to do., twice", blocking five dependents.

## Acceptance criteria

- `role-fix.md` gives the fix agent a report for a round whose prompt findings need no change: `checks=<the branch's head, unchanged>` and `noop=<why, in one line>`, and nothing else, with nothing pushed and no decisions comment. It applies only to a round of findings that came in the prompt alone ("A finding that comes in the prompt"); a round that answers a review answers it in its decisions comment as today, rejecting what needs no change. `stopped=` is reworded to mean the agent couldn't do the round.
- The driver takes a `noop=` as the round done only when the round it dispatched was prompt-only, carried no `hold=` and no judge's `decision=...: fix: ...` line (a hold must hold the PR, and a judge decided that finding needs a fix), and the branch's head is still the one the round started from. Then: no failed attempt, the carried lines are done with, the reason is kept for the run's report and given as a notice, and the PR goes on to what `sdd round` says next. Any other `noop=` is a failed attempt, with the lines handed back. Tests:
  - a task whose prompt-only fix rounds report `noop=` twice in a row isn't dropped, and goes on to review or approval;
  - a fix agent that reports `stopped=` twice still drops the task;
  - a `noop=` from a round that also had a review to answer is a failed attempt, and the next fix agent gets the round's prompt lines again;
  - a `noop=` from a prompt-only round that carried a `hold=` line is a failed attempt.
- The spec `sdd-orchestrate`, "Limits", says a fix round that finds its findings need no change ends the round and isn't a failed attempt, with a `Why:` citing the 2026-12-07 run.

## Notes

- Code: `handle_fix` and `failed_attempt` in `ai-workflow/features/sdd/bin/sdd-orchestrate`. Today a report with `checks=` and no `stopped=` already counts as the round done in any kind of round, so the change is mostly accepting `noop=` where it's allowed and refusing it elsewhere. Tests in `ai-workflow/features/sdd/tests/test_orchestrate.py`; the tests that put lines in a task's inbox from inside a behaviour show how to get a prompt-only round.
- Which kind of round was sent: the driver records it on the agent when it dispatches (the branch of the next-step code that sends inbox and `for_fix` lines without a review to answer), and keeps it where a dispatch is redone after a network stop (`redo`) and in the run file, so it survives a restart. Don't infer it from the prompt text: `PROMPT_FINDINGS` quotes the same role section and goes into review-answering and final-fix prompts too. A final fix is never prompt-only.
- The handback lines are a contract parsed by the driver (ADR `2026-11-23-agents-get-role-files-and-report-in-lines`): add `noop=` to the Handback block of `role-fix.md`; a report stays within its 12 lines. `FIRST_KEY` needs no change while `noop=` comes with `checks=`.
- A no-op round doesn't clear earlier failed attempts under the same key, as a round that pushed doesn't.
- The lines a no-op round carried are done with, not handed back: the agent decided them.
- `fix-round-merges-conflicting-main` builds on this: a branch that conflicts with main is never a no-op round.
