---
title: Tasks carry areas
after: []
arch: []
rules: []
spec: [merge-review-areas]
claimed: 2026-12-01T22:19:53-03:00 axel.lijdens@gmail.com 8cea31
---

## Goal

Tasks carry `areas:` like records and specs, so a run can tell which PRs fall in the areas the user reviews.

## Acceptance criteria

- `sdd new --areas <area>...` writes `areas:` to the task, and `sdd set <task> --areas <area>...` changes it; `sdd set <task> --title` is refused.
- `sdd show` prints an `areas:` line, `sdd list --json` includes `areas`, and `sdd areas` counts tasks in every state.
- An area with whitespace is rejected wherever areas are given (a test fails when it's accepted), and `sdd validate` warns about an existing one, naming `sdd set` as the fix.
- `planning.md` asks for the narrowest areas that fit on every task, and `overview.md` and `managing.md` say tasks carry areas.

## Notes

Marker fields are split on whitespace, which is why areas can't contain it (`review-marker-areas`).
