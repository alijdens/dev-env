---
title: Runs leave PRs in the user's review areas to the user
after: [task-areas, review-marker-areas]
arch: [2026-12-01-run-settings-default-per-repo-chosen-per-run]
rules: []
spec: [merge-review-areas, sdd-orchestrate]
uses: [sdd-orchestrate]
claimed: 2026-12-01T22:55:47-03:00 axel.lijdens@gmail.com e92e8b
---

## Goal

An orchestrated run approves but never merges a PR in an area the user reviews, with a repo default and a per-run choice of those areas.

## Acceptance criteria

- `sdd init --review-area <area>...` writes `sdd-review-areas:` (`none` drops it) in shared mode, and `sdd config` reports `review_areas`.
- `sdd orchestrate start --review-area <area>...|none` replaces the repo's areas for the run (`none` clears them); without the flag the repo's line applies; the run records them at start, and status and the progress page show them.
- At approve, after the risk check, a PR whose task or review areas fall under a review area is approved and left to the user, with a reason naming the area; with review areas set and no `areas` from `sdd round`, it is left to the user saying the review named none. Each case has a test that fails without its branch: the task's areas, the review's areas, the missing field.
- A review area covers itself and what's under it, not its parent or a sibling sharing its prefix (`web/uikit` against `web/ui`); a test fails when the `/` is dropped from the match.
- A PR outside the review areas still merges; a test shows the flag replacing the repo's line, and `none` merging over it.
- `orchestrating.md` ("Inputs", "Merge"), the `sdd-orchestrate` skill (`review=<area>...|none`, and the confirmation line stating the run's review areas) and the `sdd-setup-task-workflow` skill (asks whether the user reviews some areas; no answer leaves the line out) describe it.

## Notes

`world.review()` in the tests gets an `areas` argument with a default, so existing tests keep merging.
