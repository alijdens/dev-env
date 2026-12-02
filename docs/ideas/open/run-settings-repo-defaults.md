---
title: Repo defaults for the merge policy, approval and concurrency
areas: [sdd/orchestrate]
after: [merge-waits-in-review-areas]
tasks: []
arch: [2026-12-01-run-settings-default-per-repo-chosen-per-run]
rules: []
raised: 2026-12-01
---

## Idea

Give the merge policy, approval and concurrency an optional repo line each, with the run flag replacing it, as `2026-12-01-run-settings-default-per-repo-chosen-per-run` says run settings should work.

## Context

Today only models (`sdd-models:`) and, once `merge-waits-in-review-areas` is done, review areas have a repo default. The merge policy's line can't be `sdd-merge:`, which already holds the merge method (`hosting.md`). A repo line that merges by risk means unattended merges the user didn't type at launch, so the run's confirmation must state where each setting came from.

## Outcome
