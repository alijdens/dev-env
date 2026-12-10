---
title: Tasks can ask for the user's review of their PR, saying what to check
areas: [sdd/cli, sdd/planning]
after: []
arch: []
rules: [2026-12-09-user-review-only-where-needed]
spec: [user-review, sdd-planning]
claimed: 2026-12-09T22:31:04-03:00 axel.lijdens@gmail.com c18428
---

## Goal

A task can carry `user-review: <what the user checks>`, set at planning, so its PR waits for the user's review and they know what to look at (feature spec `user-review`). This task adds the field to the CLI and the guidance that keeps it rare; the run's handling is `run-leaves-user-review-tasks`.

## Acceptance criteria

- `sdd new <slug> ... --user-review "<text>"` writes `user-review: <text>`, raw like `title`; `sdd set <task> --user-review "<text>"` replaces it in any state, and `--user-review` with no text removes the key, as `--areas` with no values clears areas. Both refuse a text that is empty or spans lines. `--user-review` applies only to tasks: on a name shared with a record or spec it picks the task, and on a record or spec alone it fails. `sdd set` keeps refusing `--title` for a task, and its "nothing to set" error and help name the new flag.
- `sdd show` prints `user review: <text>`, which `sdd brief` (worker and `--review`) carries through its status part; a test shows it in both. `sdd list --json` and `sdd ready --json` carry `user_review` (empty string when unset), and their help lists it. `sdd ready` adds it as the last column, after `worker`; its help and the tests that pin rows follow.
- `sdd validate` fails on a task whose `user-review:` is present but empty; a test fails without that check.
- A text with `:`, `"` and `#` round-trips through `new`, `set` and `show`; a test pins it.
- The `--user-review` help says it is for work the user asked to review or agents can't verify, and that it blocks unattended merges.
- Shipped guidance follows rule `2026-12-09-user-review-only-where-needed`:
  - `planning.md` ("Tasks", next to `--needs`): when the planner proposes it (only the two cases of the rule, with the reason, agreed by the user in the session), what it costs (a run waiting on the user), that risk alone isn't a reason, and how it differs from `needs` and review areas.
  - `overview.md`, next to `needs`: what the field means in a sentence.
  - `working.md`, step 6: a PR of a marked task has a "For your review" section saying how to check what the marker names and what the agents verified around it.
- Spec `sdd-planning`, "What an agent can't do alone is marked", says why the marker exists next to `needs`, with the rule.

## Notes

- `needs` is the pattern to follow through `bin/sdd` (`cmd_new`, `cmd_set`, `cmd_show`, the `list`/`ready` rows, the brief); `user-review` is a scalar like `title`, not one of `LIST_KEYS`.
- `run-leaves-user-review-tasks` reads `user_review` from `sdd list --json`: keep that name.
- Tests go in `tests/test_sdd.py`.
