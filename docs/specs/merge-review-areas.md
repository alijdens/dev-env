---
title: PRs in the areas the user reviews wait for them
areas: [sdd/orchestrate, sdd/review, sdd/planning]
arch: [2026-12-01-run-settings-default-per-repo-chosen-per-run, 2026-11-18-review-state-lives-in-pr-comments]
rules: [2026-10-31-the-user-owns-the-decisions, 2026-12-09-user-review-only-where-needed]
---

# PRs in the areas the user reviews wait for them

## Goal

The user names areas whose PRs they review themselves ("UI tasks need my review"). An orchestrated run builds, reviews and approves those PRs as usual but never merges one: it leaves it to the user, whatever its risk and the run's `--merge`. When it's unclear whether a PR is in such an area, it goes to the user: an unattended merge there is what this feature exists to prevent.

## How it works

- **Which areas.** The repo's default is an optional `sdd-review-areas: web/ui ios` line in the agent-file section, written by `sdd init --review-area <area>...` (`none` drops it) and reported by `sdd config` as `review_areas`. A run chooses its own with `sdd orchestrate start --review-area <area>...|none`, which replaces the repo's for that run; local mode has only the flag. Without either, merges go by risk only. The `/sdd-orchestrate` skill takes `review=<area>...|none`, and its confirmation line always states the run's review areas.
- **Matching.** A review area covers itself and everything under it: `web/ui` covers `web/ui/forms`, not `web` or `web/uikit`.
- **A PR's areas** are the union of its task's areas and the areas its reviews report:
  - Tasks carry `areas:`, set at planning with the narrowest areas that fit (`sdd new --areas`, `sdd set <task> --areas`); `sdd show`, `sdd list --json` and `sdd areas` include them.
  - The review marker reports the areas the diff touches, the same ones the reviewer picks for `sdd checks --area`: `... risk=medium areas=web/ui/forms,backend/api`. A re-review reports those of its fix range. `sdd round --json` returns `areas` at `approve` as the union over all the PR's reviews, since a re-review sees only the fixes. The reviewer isn't told which areas the user reviews, so what it reports describes the diff.
- **The run's decision** at approve, after the risk check: a task marked `user-review:` (spec `user-review`) is approved and left to the user under any merge policy and whatever the run's review areas, `none` included, since the marker is the plan's, not a run setting ("you review this task: check the layout on mobile and desktop"); when its risk is above the policy too, the reason carries both ("risk high is above merge=medium; you review this task: ..."). Otherwise, a PR whose task or review areas fall under a review area is approved and left to the user ("touches web/ui/forms, which you review (web/ui)"). When review areas are set and the last review has no `areas=`, the PR is left to the user too ("the review named no areas, and you review web/ui"). With `--merge none` review areas change nothing; a marked task's reason still names its marker.

## Shape

- Areas can't contain whitespace, since marker fields are split on it: `check_areas` rejects it, and `sdd validate` warns about existing areas with whitespace.
- The run records its review areas at start, like its models, so a restarted driver keeps them; status and the progress page show them next to the merge policy.
- Out of scope: using a task's areas to choose its review checks. Planned areas are coarser than the ones a diff touches.
