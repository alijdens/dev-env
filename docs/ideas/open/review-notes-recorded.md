---
title: Reviewers' notes and pre-existing problems are recorded or handed over, not left in the run report
areas: [sdd/orchestrate, sdd/review]
after: []
tasks: []
arch: []
rules: []
raised: 2026-12-03
---

## Idea

What a reviewer reports beside its findings shouldn't live only in an orchestrated run's `report.md`: a user who doesn't read the report never learns of it. Each such item would either become a recorded task (`sdd new --bug` / `--tech-debt`), an idea, or something the run hands to the user, the same "record it or hand it over" rule unfixed low findings now follow. Two kinds are concerned:

- **Planning observations**: a task that should have been split, a missing link, a criterion the plan got wrong (reviewers' `note=Planning: ...` lines).
- **Pre-existing problems**: bugs a reviewer notices in code the PR didn't introduce, which aren't the PR's to fix.

Open points: who records them (reviewers are read-only, so the fix worker, the orchestrator at the end of the run, or a planning session), whether every note deserves a task (many are observations, and a task each would be noise), and how duplicates across rounds and PRs are avoided.

## Context

- Raised in `sdd-orchestrate-merges-with-known-low-findings.md` (turnos, runs `account-lists-as-rows-2`/`-3`, 2026-12-02), section "Related": PRs merged with known low findings left only as report notes; the fix for those (every low fixed or recorded as a task before merge) left these two kinds as they were.
- Where notes come from: `ai-workflow/features/sdd/docs/reviewing.md`, "Report", the **Notes** paragraph (observations and planning findings that aren't findings); `role-review.md`, Handback, `note=` lines.
- Where they end: `lib/sdd/orchestrate.py`, `handle_review` appends `note=` lines to the task's report, and `keep_for_report` keeps `note` from other agents; `report.md` is the only place they surface (`orchestrating.md`, the report paragraph).
- The rule this would extend: `role-fix.md`, step 1, an out-of-scope finding that names a real problem needs a task the decision names, which `role-rereview.md` and the judge check.

## Outcome
