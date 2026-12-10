---
title: Re-plan run-refuses-outside-prereqs after Bugbot's findings on #60
tasks: [run-refuses-outside-prereqs]
arch: []
rules: []
blocks: [run-refuses-outside-prereqs]
asked: 2026-12-10
answered: 2026-12-10
---

## Question

How should `run-refuses-outside-prereqs` change so its error suggests only remedies that work, and its `add` check in a run with targets counts prerequisites skipped for their `needs`?

## Context

Bugbot on the plan PR #60 (task file at commit 307a86bf):

- Line 17: the example error lists `d (in progress elsewhere)` and suggests adding the prerequisites or `--target c`. Neither starts `c` while `d` is someone else's; only `--allow-outside-prereqs` does.
- Line 28: in a run with targets, `add` is said to find only in-progress prerequisites outside. A prerequisite in the target's closure that the run skips for its `needs` is outside too, so the add would be accepted and the task would wait until the end report.

Also related: a target marked `needs` never starts, and `add` in a target run doesn't count as naming the task (`sdd-orchestrate-target-with-needs-never-starts.md`, seen 2026-12-10). The task is held until the plan is updated; re-planning it answers this question.

## Answer

Re-planned (2026-12-10, user: "whatever is best"):
- The error now offers only the remedies that start the task, per reason. A prerequisite in progress elsewhere gets waiting or `--allow-outside-prereqs`, never "name it" or `--target`.
- `add` in a run with targets counts a prerequisite in the closure as outside when it is skipped for its `needs`.
- The task now comes after the new task `named-targets-run-despite-needs`, which makes targets count as named, and uses its definition of named.
