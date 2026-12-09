---
name: sdd-planning
description: >-
  Designs a feature in a project that uses the task workflow and records it as a feature spec, architecture decisions, business rules, tasks and their dependencies.
  Use when the user invokes /sdd-planning or asks to plan or design a feature that breaks up into several steps in such a project, or to plan one of its recorded ideas.
---

# Planning a Feature

## Data root

- If the user gave a directory (e.g. `/sdd-planning ../foo-docs`), pass `--dir <directory>` on every `sdd` command. If it has no task layout yet, ask before creating it with `sdd --dir <directory> init`.
- Otherwise `sdd root` must succeed. If the project isn't set up, stop and ask where the data should live (setting it up is the `sdd-setup-task-workflow` skill).

## What to plan

If the user named no feature, don't assume one: ask whether to plan something new or pick up a recorded idea, offering the ones ready to plan (`sdd/planning.md`, "Pick what to plan"). Read them where the session will plan: with `--dir` when the user gave a directory; otherwise, in shared mode, as main has them (`sdd --main ideas`), since the worktree below doesn't exist yet.

## Where to work

A plan is built on main as everyone merged it (`sdd/planning.md`, "Start from main"), while the user's checkout may be behind, dirty, or on another branch. So in shared mode, unless the user gave a directory or asks to work in place, the session never works in the user's checkout: once the feature is known, `git fetch origin`, create a worktree at `../<repo>-worktrees/plan-<feature slug>` on a branch `plan/<feature slug>` from `origin/main` (reuse the path if it exists and is clean; otherwise pick a fresh one), pass `--dir <worktree>/<data root>` on every `sdd` command, and read the code there too, so the design and the dry runs see the code as main has it. Don't pull, stash or switch branches in the user's working copy. Invoking this skill authorizes that worktree and its branch, nothing else. Say in one line where the session is working. Remove the worktree once the plan is merged; if the user leaves it unshipped, push the branch, say its name and leave the worktree in place.

Working in place, `sdd stale` must pass first: it fails when the data root is behind `origin/main` or has uncommitted changes. `sdd stale --fix` syncs when nothing would be lost; if it keeps changes, ship or ask about them first. Never plan on a stale view.

In local mode there is nothing to sync: work in place.

## Instructions

Read and follow, in order:

1. [overview.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/overview.md) and [managing.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/managing.md): the `sdd` CLI, modes and layout, and how the data changes.
2. The project's `goal.md` and `principles.md` at the data root, when they exist (`sdd doc list`): the feature is designed to serve the goal within the principles, never in isolation. If a doc is missing or a draft, say so once and continue; writing it is the `sdd-setup-task-workflow` skill.
3. [planning.md]({{AI_WORKFLOW_DOCS_DIR}}/planning.md): how to shape the design.
4. [sdd/planning.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/planning.md): understanding the feature and loading the decisions and work it builds on (`sdd context`), proposing its shape, rules and tasks, then writing the agreed plan as a feature spec, ADRs, business rules, tasks and dependencies.
