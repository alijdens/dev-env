---
title: A CLI does the workflow's mechanics, so agents run a command instead of following steps
status: proposed
date: 2026-10-31
areas: [sdd/cli]
supersedes: []
amends: []
---

# A CLI does the workflow's mechanics, so agents run a command instead of following steps

## Intent

Simplify the agents' work. The user: "why tell you 'run ls, then grep, then ...' if i can just provide a simple command for it? that's the spirit behind sdd. We provide a CLI to 'automate' or 'simplify' work for the agents".

## Context

The workflow keeps tasks, records, questions and their links as files. Each operation on them (claim a task, find what is ready, collect what a task must read, link a question) is several file reads, moves and edits that every agent would otherwise do by hand from a doc, each time slightly differently. In a day-long orchestrated run (2026-10-31), agents edited frontmatter by hand to add a task to a question or an amendment to an accepted ADR, because no command did it; `sdd link` was added for that.

## Decision

- What an agent would otherwise do in several steps is a `sdd` command: `ready`, `start`, `brief`, `link`, `round`, `ship`, ...
- Docs describe what to do and why, and name the command that does it.
- When agents keep doing something by hand, that is a missing command: add it, rather than a longer doc.
- Editing a file directly stays possible; the commands are the easy, consistent path, not a lock.

## Alternatives considered

- **Docs that describe the steps.** Every agent re-derives them, spends turns on them, and does them a little differently; a mistake shows up later as broken data.
- **Tool-specific integrations** (an MCP server, a Claude Code plugin). They tie the workflow to one tool; a CLI works from any agent that has a shell.

## Consequences

- The CLI grows with the workflow, and its tests are where the workflow's mechanics are pinned.
- An agent needs `sdd` on its `PATH`, which the installer provides.
