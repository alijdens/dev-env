---
title: The setup is split into features, installed or left out as a whole
status: accepted
date: 2026-11-02
areas: [install]
supersedes: []
amends: []
---

# The setup is split into features, installed or left out as a whole

## Intent

Install only part of the setup when the rest isn't wanted. The user: "We do features so that we can install just a part of it if we don't want everything. Like, maybe i want core stuff only (no sdd)".

## Decision

- Everything installable lives in a feature, one directory under `ai-workflow/features/` holding all its parts (docs, skills, `bin/`, `lib/`, shell snippets, plugins, tests), found by name. `core` is always installed.
- `install.sh --features` selects which ones; the selection is remembered, and leaving a feature out unlinks everything it installed.
- Instructions, docs and skills are tool-agnostic; what only works in one tool lives under the feature's `plugins/<tool>/`.
- Two features shipping the same skill, command or plugin name fail the install instead of one replacing the other.

## Alternatives considered

- **One tree installed whole.** No way to leave out a part like the task workflow on a machine that doesn't use it.
- **Directories by kind (`docs/`, `skills/`, `bin/`) across features.** What belongs together is spread out, and removing one part means knowing all its pieces.

## Consequences

- A feature must work without the others except `core`; a dependency between features would be a new decision.
