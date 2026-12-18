---
title: Accept that a commit pushed while the host holds a merge can land unreviewed?
tasks: [orchestrate-dst-harness]
arch: [2026-11-28-a-deterministic-driver-runs-orchestration, 2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
blocks: [orchestrate-dst-harness]
asked: 2026-12-18
---

## Question

When the host holds a merge (auto-merge or a merge queue), a commit pushed to the PR's branch before the run next looks at it can land without a review. Which holds?

1. Accept the window: task `orchestrate-dst-harness`'s criterion 1 ("No PR is merged with a head commit newer than its latest approved review commit") holds only as of what the run has seen.
2. Close it: the run stops leaving merges waiting on the host.

## Context

- Raised by finding 3 of round 1's review of PR #122.
- `Driver.check_merge` (`ai-workflow/features/sdd/lib/sdd/orchestrate.py`) compares the branch's head with the requested one only when the run looks, and then withdraws the merge. `docs/specs/sdd-orchestrate.md`, the merge policy section, says the same: "A commit pushed between the run's looks at the branch can still land."
- The simulation (`ai-workflow/features/sdd/tests/test_orchestrate_dst.py`) checks the head when a merge is requested (`check_merge_request`) and after a fault-free tick (`check_queued`), never when the host lands it, so it asserts the weaker invariant of option 1.
- The GitHub host passes `--match-head-commit` with `--auto` (`ai-workflow/features/sdd/lib/sdd/ports.py`, `pr_merge`). Recalled, not checked: GitHub checks that head only when the request is made, so it doesn't bound what auto-merge lands later.
- Assumed meanwhile: nothing is decided; the PR keeps option 1's behavior and waits. Option 2 would change how PRs land in repos whose merges wait on checks or a queue (ADR `2026-11-25-how-a-pr-lands-is-the-repos` leaves that to the repo), so it may not be possible there at all. If option 1 is wrong, an unreviewed commit can reach main.

## Answer
