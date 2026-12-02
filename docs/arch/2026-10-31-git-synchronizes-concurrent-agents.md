---
title: Workflow state is files in git, and git synchronizes the agents that share it
status: proposed
date: 2026-10-31
areas: [sdd/cli, sdd/records]
supersedes: []
amends: []
---

# Workflow state is files in git, and git synchronizes the agents that share it

## Intent

Let several agents work on one project at once without claiming the same task, and without a service of their own to coordinate through.

## Context

Agents run in separate sessions, worktrees and machines. The only thing they all reach is the repository and its remote.

## Decision

- Tasks, records, questions and ideas are files in the repo (or in a data repo it points to). A task is one file, its state is the directory it is in, and its prerequisites are a list in its frontmatter, so branches that add or finish different tasks touch different files and merge cleanly. The dependency graph is derived, never stored.
- A claim is a push to main that moves the task to `in-progress`. The first push wins; the other agent's push is refused and it picks another task.
- What isn't a task file (a run's per-task lock, a rework request) is a ref pushed without force, so the same rule holds: the first push wins.

## Alternatives considered

- **A database or a coordination service.** Another thing to run and reach from every machine, and the history of the plan would live outside the code it describes.
- **Local lock files.** They hold only on one machine.

## Consequences

- Every claim and planning change is a commit on main: the plan's history is in git, next to the code.
- Two agents can race for a task; the loser spends a fetch and a refused push.
- Local mode, for repos the user doesn't own, has no remote to synchronize through: claims are plain file moves on one machine.
