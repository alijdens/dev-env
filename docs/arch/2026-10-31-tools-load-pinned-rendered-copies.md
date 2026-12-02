---
title: Tools load rendered, pinned copies of the setup, never the working tree
status: proposed
date: 2026-10-31
areas: [install]
supersedes: []
amends: []
---

# Tools load rendered, pinned copies of the setup, never the working tree

## Intent

Edit the setup without affecting the agents and processes using it, and install it on any machine without editing a path.

## Context

During a day-long orchestrated run (2026-10-31), the installed tools followed the checkout: switching this repo to a branch without `sdd` for three minutes broke every worker mid-run. The instructions also need the docs' absolute path, which differs between machines.

## Decision

- `install.sh` renders the selected features into `.rendered/`, substituting `{{AI_WORKFLOW_DOCS_DIR}}` with this checkout's path, and links each tool's config to the rendered copies. It never edits tracked files.
- A render builds the whole tree and swaps it in, so a session starting mid-render sees the old copy or the new one, never half of each.
- Git hooks re-render after pulls and checkouts only on the default branch. On a feature branch, the user runs `install.sh` by hand to try its version.

## Alternatives considered

- **Link tools to the working tree** (what it was). Every edit, branch switch or half-applied pull reaches running agents at once.
- **Edit paths into the tracked files at install.** Every `git pull` then conflicts with the install.

## Consequences

- A change to the setup reaches tools only after a render; forgetting it on a feature branch means testing the old version.
- An agent run started an hour ago keeps the commands, docs and skills it started with.
