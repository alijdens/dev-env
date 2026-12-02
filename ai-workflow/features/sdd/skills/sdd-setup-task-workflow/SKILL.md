---
name: sdd-setup-task-workflow
description: >-
  Sets up or updates the task and architecture decision workflow in a repository, and writes or revises its project docs (goal, principles) through a guided interview.
  Use when the user asks to initialize, set up, configure, or update the task workflow in a repo, or to write, review, or update the project's goal or principles.
---

# Setting up the Task Workflow

Read [overview.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/overview.md) for the modes and layout, then pick the mode with the user:

- **Shared** (repos you own or collaborate on): `sdd init [path]`. `path` is relative to the repo root (default `docs`). It creates the layout and adds a section with the `sdd: <path>` line and instructions for agents to the repo's agent file: `--agent-file AGENTS.md|CLAUDE.md` picks it; without the flag it's the file that already has the section, else the first of those that exists, else `AGENTS.md`. Claude Code only loads `CLAUDE.md`, so when the section lands in `AGENTS.md` and the repo is used with Claude Code, tell the user to add a `CLAUDE.md` with an `@AGENTS.md` line (or pass `--agent-file CLAUDE.md`). Pointing `path` at another checkout (e.g. `../project-tasks`) keeps the data in a separate repo, which then has to be cloned at the same relative location on every machine.
- **Local** (repos you don't own): `sdd init --local <path>`, with `path` outside the repo (e.g. `~/task-data/<project>`). It creates the layout there and records it only in the clone's git config; no tracked file changes.

## Project docs

Right after a first `sdd init`, offer to write `goal.md` and `principles.md`, and run the interview in [project-docs.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/project-docs.md) for the ones the user wants. The same doc covers writing a skipped one later and revising an existing one when the goal or the rules change: read it before touching either file, and don't write them any other way.

## Updating

Re-running `sdd init` (or `sdd init --local`) without a path keeps the current one. It recreates missing state directories and their `.gitkeep` files, and in shared mode rewrites the section between `<!-- sdd:start -->` and `<!-- sdd:end -->` in the agent file with the current instructions. Passing a path moves the configuration to it; it doesn't move existing data.


## How PRs land

In shared mode, select the hosting service and ask how a PR reaches main in this repo, and record both, so every agent and run works with them instead of guessing ([hosting.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/hosting.md)). The workflow doesn't decide the CI/CD strategy; it only has to know it.

1. **The host.** The workflow supports GitHub, through `gh` logged in to the repo's host. A repo hosted elsewhere, or one that merges through a bot rather than the host's merge (bors, Mergify), can't use shared mode yet: say so, and offer local mode.
2. **The CI/CD strategy.** Look it up first, then confirm it with the user in a few lines:
   - the merge methods the repo allows and whether it allows auto-merge: `gh api repos/{owner}/{repo} --jq '{allow_squash_merge, allow_merge_commit, allow_rebase_merge, allow_auto_merge}'`;
   - what the default branch requires before a merge (status checks, a merge queue, branches up to date): its rulesets, `gh api repos/{owner}/{repo}/rules/branches/<branch>`, and its classic branch protection, `gh api repos/{owner}/{repo}/branches/<branch>/protection`, which needs admin access: when it's refused, ask the user;
   - and the CI the repo runs on PRs, from its workflows, to name the checks in the summary.

   Required checks or a queue mean `--auto-merge yes`, which also needs auto-merge allowed in the repo's settings; propose turning it on when it isn't. Nothing required means `--auto-merge no`: a PR merges as soon as it's asked to.
3. **Record** it: `sdd init --host github --merge-method <method> --auto-merge yes|no`.

Re-running `sdd init` keeps what was recorded unless a flag changes it.

## Models

Orchestrated runs use a model per slot ([orchestrating.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/orchestrating.md), "Models"). Ask whether the repo should use others than the built-in defaults, and record them with `sdd init --model-default|--model-light|--model-stronger <model>` (`none` drops one); `sdd config` shows what is recorded.

## Review areas

In shared mode, ask whether there are areas whose PRs the user reviews themselves ("UI changes need my review"): orchestrated runs approve those PRs and never merge one, whatever the run's merge policy ([orchestrating.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/orchestrating.md), "Merge"). Record the ones they name with `sdd init --review-area <area>...`, each covering what's under it, using the areas the project already has (`sdd areas`) where they fit; it replaces the ones recorded, and `none` drops them. No answer, or none, leaves the line out: merges then go by risk only, and a run can still name its own.

## CI

In shared mode, once the layout is in place, suggest a CI step running `sdd validate` on pull requests and on pushes to main. Each branch's own checks can't catch everything: two branches can each add a valid dependency that only forms a cycle once both are merged, and a cycle means the tasks in it can never start. It also catches hand edits and broken links between tasks, ADRs, rules and specs. The job needs Python 3, git, and the `sdd` script (a single file); ask the user how CI should get it. Have it fetch the main branch too (e.g. `fetch-depth: 0`): without `origin/main`, the check that accepted ADRs and rules weren't rewritten is skipped. Add the step only if the user agrees.

## Verifying

`sdd root` shows the data root and mode; `sdd doc list` the project docs' status; `sdd validate` checks the data.
