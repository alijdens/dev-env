---
title: How a PR is checked and lands on main is the repo's, and the host is reached through sdd host
status: proposed
date: 2026-11-25
areas: [sdd/hosting]
supersedes: []
amends: []
---

# How a PR is checked and lands on main is the repo's, and the host is reached through sdd host

## Intent

Let the workflow be adopted by any repo, whatever its CI/CD, with minimal portability across hosting services. The user: "merge queues, CI/CD, etc are out of the scope. This is something that should be defined per project/repo. We just have to make sure the workflow can be adopted in any of those cases." And on the hosting service: "let's move the integration to this repo and the setup selects it and asks for the ci/CD strategy used", supporting, "for now the simplest option which is we just support gh".

## Context

In a run of thirteen PRs with three in flight (2026-11-15), in a project with no CI whose checks had to pass locally on the PR merged into current main, every merge sent every other open PR back to its worker to merge main and re-run the checks, several times per PR. With CI the checks run on each PR by themselves, and a merge concerns only the PRs it conflicts with.

## Decision

- What gates a merge (required checks, a merge queue, an up-to-date rule, nothing) and the merge method are the repo's. The workflow works with any of them and imposes none.
- The workflow reaches the hosting service only through `sdd host <verb>`: open a PR, read its state, merge it, mark it ready, approve it, post and list comments. The integrations live in the workflow, one per hosting service, and a repo selects one (`sdd-host: <name>`). GitHub, through `gh`, is the only one so far, and the default. The driver, `sdd` and the role files call nothing else.
- Setup selects the host, asks how a PR reaches main (merge method, required checks or a queue, so whether to ask for auto-merge) and records both in the agent-file section.
- The driver merges by asking the host to, then acts on what the PR's state says: merged, waiting (on checks or a queue), conflicting with main or failing a check (a fix worker), refused for a reason it can't map (the user). It runs no checks of its own, doesn't merge main into branches, and doesn't serialize merges.
- The host has PR comments: the review loop keeps its markers there (`2026-11-18-review-state-lives-in-pr-comments`).

## Alternatives considered

- **The driver serializes merges, merges main in and runs the project's checks before each merge** (what it was). It reimplements a merge queue for repos that may already have one, and concurrent runs would need a merge lock shared between them.
- **Setup writes a hosting script into the repo** for a host or merge flow no integration covers. Each repo would carry code the workflow's tests can't cover, and no repo needs it yet.
- **No dependency on comments, with the markers in git notes or a review branch**, so plain git without a hosting service works too. A larger change with no repo that needs it yet.

## Consequences

- In a repo whose merges wait on nothing, two PRs that each passed their checks can break main once both land. That is the repo's choice, as it is for people working in it.
- A project without CI says in its own instructions when main is brought in and who runs the checks.
- A repo on another host, or one that merges through a bot rather than the host's merge, can't use shared mode until an integration for it is added.
