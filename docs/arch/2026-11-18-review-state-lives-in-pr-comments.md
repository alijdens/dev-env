---
title: A PR's review state lives in marked PR comments, and sdd round derives the next step from them
status: accepted
date: 2026-11-18
areas: [sdd/review, sdd/orchestrate]
supersedes: []
amends: []
---

# A PR's review state lives in marked PR comments, and sdd round derives the next step from them

## Intent

Nothing that drives a PR's review loop should have to hold its history: not the orchestrator, not a worker. The PR holds it, and anyone can read it from there.

## Context

In a run of twenty PRs (2026-11-18), every finding passed through the orchestrator three times (the review, the fix prompt, the re-review prompt). Its triage rejected about 20 findings in 16 PRs; about 4 needed what only it knew, and about 9 weren't findings at all. In a later run (2026-11-22), a compaction lost the rule that fix rounds go to new workers, and the same worker and reviewer were resumed round after round, past the cap.

## Decision

- A review is a PR comment whose first line is a marker: `<!-- sdd-review pr= round= commit= findings= outside= risk= -->`. The fix worker's decisions on it are a comment with an `sdd-decisions` marker.
- Agents read them by comment ID through `sdd host`; prompts pass IDs, never the findings themselves.
- `sdd round` decides from the markers alone what the PR gets next (review, fix, final fix, approve, stop), with which agent and on which model.
- The worker decides what to fix, and the re-review judges its rejections; only a disputed finding goes to a judgement agent.

## Alternatives considered

- **The orchestrator relays and triages findings** (what it was). Its context grew with every finding, and most of its triage either needed no decision or needed none from it.
- **Review state in git notes or a review branch**, so no hosting service is needed. A larger change with no repo that needs it yet (`2026-11-25-how-a-pr-lands-is-the-repos`).

## Consequences

- The PR is readable by the user as the review's history.
- The markers are a format the role files, `sdd round` and the driver must agree on; a wrong count in a marker sends the PR the wrong way.
