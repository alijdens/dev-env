# Goal

## Problem

A personal development setup (shell config, AI assistant instructions, skills, tools) gets rebuilt by hand on every machine and drifts between them. AI coding agents can do far more than one-off edits, but building a complex codebase with them, with little supervision, needs a workflow that no assistant provides on its own: planned tasks, recorded decisions, reviews and merges the user can trust.

## Users

- The author, on each of their machines, and the agents working for them.
- Anyone who wants to adopt it as is: it's open source.
- Not for: people who need it to fit their own conventions. It follows the author's preferences and changes when they do.

## Goal

The author's setup installs on any machine in one step and stays in sync, and its AI workflow lets agents build complex codebases autonomously while the author keeps control of the decisions that matter.

## Success

- A new machine is fully set up with `git clone` plus `./install.sh`, with no manual steps.
- A change to an instruction or skill reaches every tool on every machine after a `git pull`.
- An orchestrated run takes a planned feature from tasks to merged PRs with the author involved only in decisions, held questions, and PRs in the areas they review.
- The same failure doesn't recur across runs: each one that led to a change is recorded with the record or spec it changed, and doesn't come back.

## Non-goals

- Configurability for anyone's conventions: options exist only where the author needs them.
- Support for every OS, shell or AI tool: Linux/macOS, bash/zsh, and the tools `install.sh` knows (Claude Code, Codex, agents, Antigravity).
- Stability for outside users: changes follow the author's preferences, with no deprecation period or migration guarantees for other installs.
- Owning how a project checks and lands code (CI/CD, merge queues): the workflow adapts to the repo's setup.

## Glossary

- **Feature**: a directory under `ai-workflow/features/`, installed or removed as a whole. Not a product feature.
- **sdd / task workflow**: the spec-driven workflow: tasks, ADRs, business rules, reviews and orchestrated runs.
- **Orchestrated run**: `sdd orchestrate` working through tasks with agents, unattended.
- **Rendered**: the copy in `.rendered/` that tools actually load, not the working tree.
