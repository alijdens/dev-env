---
title: Runs leave the PRs of tasks marked for the user's review to the user
areas: [sdd/orchestrate]
after: [user-review-field]
arch: [2026-11-28-a-deterministic-driver-runs-orchestration]
rules: [2026-12-09-user-review-only-where-needed]
spec: [user-review, merge-review-areas]
uses: [sdd-orchestrate]
claimed: 2026-12-09T23:21:44-03:00 axel.lijdens@gmail.com bc9456
---

## Goal

An orchestrated run takes a task marked `user-review:` through the whole cycle and then leaves its approved PR to the user with what to check, whatever its risk and the merge policy (feature spec `user-review`).

## Acceptance criteria

- At approve, after the risk check and before the review-area branch, a PR whose task has a `user_review` is left to the user with the reason `approved; you review this task: <text>`, under any merge policy, `all` included; a marked PR in a review area gets this reason. A test fails without the branch, and another shows an unmarked task in the same run still merging.
- A marked PR whose risk is above the policy is left to the user with both reasons in one: `approved; risk high is above merge=medium; you review this task: <text>` (also under `--merge none`); a test pins it.
- No run flag drops it: a run started with `--review-area none` still leaves a marked PR to the user; a test goes through the flag, as the existing review-area flag test does.
- The run's task rows in `status --json` carry `user_review`; from the pick on (in flight and held), text status and the progress page's Step cell show a marked task with `· your review at the end`. Tasks not yet picked show nothing. Nothing pings before the hand-over: a test checks the pings sent until then.
- The report has a `## Left for your review` section: each marked task left to the user, whatever the reason, with its text.
- `orchestrating.md` says it in "The loop" (Merge), "Report", and "Inputs" (`--review-area none` doesn't drop a task's marker); spec `merge-review-areas` covers the run's decision for both review areas and marked tasks.

## Notes

- The decision sits in `approve()` in `bin/sdd-orchestrate`, around the review-area branch; the task's data comes from `self.list` (`sdd list --json`), where `user-review-field` added `user_review`. Approving (`pr-ready`, `pr-approve`) already happens earlier in `approve()`; `hand_to_user` finalizes and sends the blocking notice that pings. Nothing new is needed after the hand-over (`rework`, a merge by hand).
- `report()` reads only the status dict, so the report section takes the text from the status rows.
- Tests go in `tests/test_orchestrate.py`, next to the review-area ones; a test marks a task through `sdd new --user-review` in its plan. Pings are in `world.pings.sent`.
