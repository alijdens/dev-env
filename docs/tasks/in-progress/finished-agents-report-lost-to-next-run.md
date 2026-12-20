---
title: A hold or dispute reported by an agent that outlived its driver is lost when another run takes the PR on
areas: [sdd/orchestrate]
after: [held-pr-dropped-on-transient-error]
arch: []
rules: [2026-10-31-the-user-owns-the-decisions]
spec: [sdd-orchestrate]
claimed: 2026-12-20T14:05:04-03:00 axel.lijdens@gmail.com 68cba3 run=axel-Precision-5570:all-2
---

## Goal

Agents run in their own session, so one can finish after its driver crashed or was killed. The run resumed reads that agent's report, but another run that takes the PR on doesn't: what only the report says is lost, and a PR its fix worker held on a question merges without the answer. The spec says a PR never goes on past a question that blocks it, and that any run on this machine that takes a PR on gets what was pending.

Found on 2026-12-17 with a probe while fixing PR #93's review: the first run's fix agent asked `q` on the branch, pushed and reported `held=q`, and its driver died before reading it. A second run over the task ran `rereview` and merged the PR, with `q` never answered.

## Acceptance criteria

- A run that takes on a PR whose last agent here finished with an unread `held=` naming an open question that blocks the task holds the PR on it, as the agent's own run would have.
- The report's `disputed=` lines reach the judge, a judge's `decision=` lines reach the next fix worker and re-reviewer, and a reviewer's `hold=` lines reach the next fix worker.
- Tests: a second run takes the PR on after the first one's fix agent finished with `held=q` unread, and holds it; the same with `disputed=`, which is judged before the re-review.

## Notes

- `Driver.unapplied` (`ai-workflow/features/sdd/lib/sdd/orchestrate.py`) already parses that report, only to tell whether the agent did its step. `reap` and the `handle_*` methods are what a resumed run applies it with.
