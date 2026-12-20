---
title: A resumed driver whose first refresh fails judges finished agents' holds against no questions
areas: [sdd/orchestrate]
after: [orchestrate-in-process-sdd]
arch: []
rules: []
claimed: 2026-12-20T15:02:26-03:00 axel.lijdens@gmail.com a67ef3 run=axel-Precision-5570:all-2
---

## Goal

A resumed driver doesn't judge a finished agent's report until it has read main's questions. Today a driver that resumes starts with empty `list` and `questions`, `resume` doesn't load them, and when the first `refresh` can't reach the remote, `tick` still runs `reap`. A worker or fix agent that finished while the driver was down and reported `held=<question>` is then checked by `blocks_task` against the PR branch's questions and an empty cache. A question that is open only on main is missed, so the hold is reported as naming no blocking question and the PR goes on instead of waiting for the user's answer.

Raised by Cursor Bugbot on PR #111 (`orchestrate.py`, `resume`, `tick` and `blocks_task`). It predates that PR: `bin/sdd-orchestrate` before the move resumed and reaped the same way.

## Acceptance criteria

- After a resume whose first refresh fails, a finished agent's report waits for a refresh that reads main, or is judged against the questions main had when the run last read them; it is never judged against an empty cache.
- A test fails when a resumed driver, with the remote out of reach, reaps an agent that reported a hold on a question open only on main and lets its PR go on.

## Notes
