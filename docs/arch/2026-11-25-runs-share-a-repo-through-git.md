---
title: Several orchestrated runs share a repo, and what is pushed is the only lock between them
status: accepted
date: 2026-11-25
areas: [sdd/orchestrate]
supersedes: []
amends: []
---

# Several orchestrated runs share a repo, and what is pushed is the only lock between them

## Intent

The user: "it seems we currently only support a single orchestrator run concurrently [...] notice that we have git to act as the 'lock' for the tasks so 2 runners couldn't concurrently start the same", and "shared paths could be replaced by a slug created for the run".

## Context

Builds on `2026-10-31-git-synchronizes-concurrent-agents`. On 2026-11-27 a run over 30 named tasks with `--merge all` merged two PRs that belonged to another run's target, started with `--merge none`: a run took on PRs outside its tasks and applied a policy nobody chose for them. Two runs taking one PR on also ran two fix workers in one worktree.

## Decision

- A run has a slug, given at start or generated. Its state and its orchestrator worktree are its own: `sdd-orchestrate/<run>/` in the git common dir, `../<repo>-worktrees/orchestrator-<run>`. Task worktrees stay per task, since a task is in one run only. The commands take `--run`, default to the only live run, and list the live runs when there are several.
- Runs coordinate only through what is pushed, never through a local file or a process ID, so runs on different machines behave the same as runs on one.
  - A task belongs to the run whose claim pushed first; the claim's deterministic branch is the lock.
  - An open PR belongs to the run holding the task's lock: a ref named after the task alone, pushed without force, held while the run works on the PR and freed when the PR is held or leaves the run. Taking a PR on again (an answered hold, the user's rework), by the run that had it or by another, needs that lock, so the first push wins whatever the reason.
- A run takes on only PRs of its own tasks: named, or one its targets wait on. Its merge policy is the user's for those tasks.
- Before dispatching a worker, the driver checks on a fresh main that the task can still start. A claim lost to another run anyway is reported as taken by another run, not as a failure.
- Concurrency and budget are per run.

## Alternatives considered

- **One run per repo** (what it was). A second run for another target has to wait for the first to end, or join it by changing its targets.
- **A lock file in the git common dir**, for picks and merges. It holds only on one machine. With merging left to the repo (`2026-11-25-how-a-pr-lands-is-the-repos`), nothing the runs share needs it.
- **One driver serving several runs.** One crash stops them all, and each run keeps its own settings anyway.
- **A PR taken on from another run merges under the stricter of both policies.** It needs the earlier run's policy pushed somewhere, since that run may be on another machine or gone.

## Consequences

- Two runs can pick the same task at once. The loser spends the start of a worker session, and the check before dispatch narrows that window.
- The driver's check for conflicts between branches sees only its own run's PRs; a conflict with another run's PR is found by the repo's checks once one of them lands.
- A run over every task takes on no PR another run started: the user names the task or targets it.
- Each run serves its progress page on its own port.
