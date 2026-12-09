---
title: A run's settings default per repo and are chosen per run
status: accepted
date: 2026-12-01
areas: [sdd/orchestrate]
supersedes: []
amends: []
---

# A run's settings default per repo and are chosen per run

## Intent

A repo has standing preferences for how its runs behave, and the user still decides each run. The user: "it's fine to have per repo defaults and per run overrides as a general rule. And defaults should be required only when it's actually needed (like the review areas, we can leave it empty so it's risk only, no problem)".

## Context

Only models had a repo line (`sdd-models:`). Planning the review areas (PRs in areas the user reviews wait for them) raised whether a run may drop a setting the repo records, so the user can make an exception for one run.

2026-12-09: a run that ended `done` with PRs held on questions was started again under its name once two were answered. It came back with the built-in defaults and every ready task, marked a PR approved against the repo's practice, began an unrelated task, and its earlier report was deleted. The user: "I think the runs should remember the original params".

## Decision

- A setting that says how a run treats the work (merge policy, approval, review areas, models, concurrency) can have a repo default: an `sdd-<setting>:` line in the agent-file section, written by `sdd init`, reported by `sdd config`.
- Each such setting has a run flag that replaces the repo's value for that run. A flag doesn't add to a list setting the repo sets, and `none` clears the setting for the run.
- The value comes from the run's flag, else what the user chose for the run when it was started before, else the repo's line, else the built-in default. The built-in default is the safe one: nothing merges, PRs are approved, no area waits for the user.
- A run the user starts again under its name keeps what they chose for it, settings and scope alike, whether it was left unfinished or ended: starting it again means going on with that run, not starting one with the defaults. A run that ended starts afresh over that scope (a new budget, its old report kept), and says on start that it took the earlier choices.
- A repo line is optional. Setup asks for one only when the workflow can't run without it; otherwise a missing line means the built-in default.
- What a run covers (its tasks, targets, budget and name) is per run only: it has no repo default.
- How a PR lands (host, merge method, auto-merge) is the repo's alone, with no run flag (`2026-11-25-how-a-pr-lands-is-the-repos`).

## Alternatives considered

- **Repo settings a run can only tighten** (a run adds review areas but can't drop the repo's). It keeps a standing rule from being bypassed by one flag, but leaves no way to make an exception for a single run short of editing the repo.
- **Per-run flags only.** Every launch would restate the repo's preferences, and a forgotten flag would silently fall back to the built-in default.
- **Refusing to start an ended run's name again**, with an error saying to start a new run with its tasks and flags. Safe, but the user has to restate every choice the run already holds, which is the forgotten-flag problem again.

## Consequences

- A run's confirmation states each setting and where it came from, so a repo default the user forgot about is visible before the run starts. A repo line that merges by risk means an unattended merge the user didn't type.
- Of the current settings, only models follow this (`sdd-models:`, `--model-*`). Merge policy, approval and concurrency have no repo line yet, and the merge policy's line can't be `sdd-merge:`, which holds the merge method.
- `sdd config` grows with each setting that gets a repo line.
