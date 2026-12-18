---
title: A hold whose question is answered on main before the hold ships
areas: [sdd/orchestrate]
after: [hold-only-on-own-questions]
tasks: []
arch: []
rules: []
raised: 2026-12-03
---

## Idea

A run that holds a PR on a question its worker put on the PR branch should still resume the PR when that question was already answered on main by the time the hold ships, instead of handing the PR to the user.

## Context

Seen on turnos (run `stored-shapes-8`, PR #2066): the worker put the open question on its PR branch; the user's answer was shipped to main (#2077, the question moved to `questions/answered/`). The next run still tried to ship the hold: the branch's open copy duplicated the slug, `sdd validate` failed, and the run handed the PR to the user. It took a `rework` telling the fix worker to delete the branch's copy. `hold` in `ai-workflow/features/sdd/lib/sdd/orchestrate.py` copies the branch's question to main and ships it without checking main's answered questions. Left out of task `hold-only-on-own-questions`, which changes what `hold` accepts, so it waits for that task.

## Outcome
