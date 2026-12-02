---
title: The CLI documents itself; docs cover only the basic operations
status: accepted
date: 2026-10-31
areas: [sdd/cli]
supersedes: []
amends: []
---

# The CLI documents itself; docs cover only the basic operations

## Intent

Write fewer docs, and have fewer of them go stale. The user: "we don't have to add a ton of docs explaining how to use it. We just explain the basic operations but for more advanced use (if ever needed) the agent can explore the CLI. This benefits that we reduce the amount of docs we write and that it's less likely to have outdated docs, because most docs will be the code".

## Context

Every agent loads the workflow's docs for its step, so each line in them is paid for on every task. A doc that lists every flag of every command is long, and wrong after the next change to the CLI.

## Decision

- `sdd --help` and `sdd <command> --help` are the reference: each command, flag and output field is explained there, next to the code that implements it.
- Docs name the commands for the basic operations of each step, and say why, not every option.
- An agent that needs more explores the CLI's help.

## Alternatives considered

- **A full command reference in the docs.** Read by every agent, needed by few, and out of date as soon as the CLI changes without it.

## Consequences

- Help texts are written as carefully as docs: they are the docs for anything past the basics.
- A doc that starts listing flags is a sign the help text, or a command, is missing.
