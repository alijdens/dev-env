---
title: Agents in a run can ask for the user's review of a PR they can't verify
areas: [sdd/review, sdd/orchestrate]
after: [run-leaves-user-review-tasks]
tasks: []
arch: []
rules: [2026-12-09-user-review-only-where-needed]
raised: 2026-12-09
---

## Idea

A worker or reviewer in an orchestrated run finds that what a task must deliver can't be verified by agents (no access to the system, nothing to run), which planning didn't foresee. Today the PR can only merge by risk or be held on a question. It could instead ask for the user's review, as a planned `user-review:` marker does, with what the user should check.

## Context

Planning the `user-review` feature (spec `user-review`, 2026-12-09), the user wanted the marker for work "the model suggests because it can't decide on its own (like something they cannot test, a system they don't have access to)", and warned it "should not be abused" since it blocks autonomous runs (rule `2026-12-09-user-review-only-where-needed`). The plan covers only the marker set at planning, where the user agrees to each one. Flagging during a run has no one agreeing in the moment, so it needs its own guard: who may raise it (the reviewer, whose marker already carries `risk=` and `areas=`, `role-review.md`, step 1), how the report shows how often it was used, and how it stays within the rule. Review state lives in PR comment markers (ADR `2026-11-18-review-state-lives-in-pr-comments`), so the flag would likely be a marker field `sdd round` unions, as it does `areas`.

## Outcome
