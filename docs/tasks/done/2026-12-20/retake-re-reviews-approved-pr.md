---
title: Re-review an approved PR that a retake added commits to
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
claimed: 2026-12-20T15:09:08-03:00 axel.lijdens@gmail.com 2b4052 run=axel-Precision-5570:all-2
---

## Goal

A task dropped after its PR was approved (a failed merge step, say) and taken again has its worker add commits to that PR. The driver then reads the old review's approval from the PR's markers, finds the branch past the approved commit and leaves the PR to the user ("no review covers the rest"), instead of reviewing what the retake added.

## Acceptance criteria

- A retaken task whose worker pushed past its PR's approved commit gets a review of the new commits, and merges by the run's policy once approved.
- A commit nobody of the run pushed past the approved one is still not merged.

## Notes

Found by `test_orchestrate_dst.py`, whose "branch moved past" cause excuses a task that was taken again: that excuse goes with this fix. The check is `Driver.request_merge`; what the next step is comes from `ops/review.py`, `review_round`, which knows only the PR's markers.
