---
title: Tasks the user asked to review wait for them
areas: [sdd/planning, sdd/orchestrate]
arch: [2026-11-28-a-deterministic-driver-runs-orchestration]
rules: [2026-12-09-user-review-only-where-needed, 2026-10-31-the-user-owns-the-decisions]
---

# Tasks the user asked to review wait for them

## Goal

A task can say that its PR waits for the user's review, and what they check: work they asked to review themselves, or that agents can't verify (rule `2026-12-09-user-review-only-where-needed`). An orchestrated run takes such a task through the whole cycle (work, reviews, fixes, approve), then leaves the PR to the user whatever its risk and merge policy. It is the per-task counterpart of review areas (spec `merge-review-areas`), a standing preference per area.

## How it works

- **Marking a task.** `sdd new <slug> ... --user-review "check the layout on mobile and desktop"` writes `user-review: <what the user checks>` to the frontmatter, one line; `sdd set <task> --user-review "..."` changes it, and with no text removes it. The text is required (`sdd validate` fails on an empty one): the user is asked to look at something.
- **Seeing it.** `sdd show` prints it as a line, `sdd brief` with the task, `sdd list --json` and `sdd ready --json` as `user_review`, `sdd ready` in a column.
- **Planning.** The planner proposes it only as the rule allows, with its reason, and the user agrees in the session. `planning.md` and the `--user-review` help say when it fits and that it blocks unattended runs.
- **Building it.** The worker's PR description gets a "For your review" section: how to check what the marker names (a command, a page, what to look for), and what the agents verified around it.
- **In a run.** At approve, after the risk check, a marked task's PR is approved and left to the user: `left to you: approved; you review this task: check the layout on mobile and desktop`. No run flag drops it: it is the plan's, not a run setting (unlike `--review-area none`). From the pick on, status and the progress page show the task as waiting for the user's review at the end, without a ping, and the report lists the tasks left for it. What follows is as for any PR left to the user: they merge it, or send it back with `sdd orchestrate rework`.
- **Not `needs`**: `needs` says an agent can't start the task without the user, and runs skip it; `user-review` lets agents build it and asks the user only at the end.

## Shape

- A scalar frontmatter field, read by the driver through `sdd list --json` like `areas` and `needs`.
- The driver's approve step gains one branch next to the review-area one; the reason quotes the marker's text.
- The tasks that build this update spec `merge-review-areas` (the run's decision at approve) and spec `sdd-planning` ("What an agent can't do alone is marked"), so the component specs hold it once this feature spec is deleted.
- Out of scope: agents asking for the user's review during a run (idea `agents-flag-user-review`).
