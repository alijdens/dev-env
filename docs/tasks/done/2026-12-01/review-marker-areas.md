---
title: Reviews report the areas a diff touches, and sdd round unions them
after: []
arch: [2026-11-18-review-state-lives-in-pr-comments]
rules: []
spec: [merge-review-areas]
claimed: 2026-12-01T21:56:43-03:00 axel.lijdens@gmail.com 4e4b8c
---

## Goal

A PR's reviews say which areas its diff touches, so a run can tell a PR that drifted into an area the user reviews, whatever its task planned.

## Acceptance criteria

- The review marker carries `areas=<a>,<b>`: the areas of `reviewing.md` step 4, always present, empty when the diff fits no area. A re-review reports those of its fix range. `role-review.md`, `role-rereview.md` and `reviewing.md` ("Report") say so, and don't mention which areas the user reviews.
- `sdd round --json` at `approve` returns `areas`: the sorted union over all the PR's reviews. A test fails when it's built from the last review only.
- When the last review has no `areas=`, the step has no `areas`; `areas=` with nothing after it gives `[]`.

## Notes
