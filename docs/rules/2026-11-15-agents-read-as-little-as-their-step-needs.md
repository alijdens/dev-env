---
title: An agent reads as little as its step needs, and finds the rest when it needs it
status: accepted
date: 2026-11-15
areas: [sdd]
supersedes: []
amends: []
---

# An agent reads as little as its step needs, and finds the rest when it needs it

## Rule

The workflow favors progressive disclosure: each agent gets what its step needs up front and a way to reach more (a command, a link, a section it reads when a case comes up), not everything that might apply. What a doc costs is its size times the agents that load it, not its length.

## Why

Every line an agent loads is paid for on every turn of its session, by every agent that loads it, and a large context also makes agents worse at what they read. The user: "the criteria to split documentation is that it minimizes what details are read on a task on average. For example, a backend task should have little to no data about frontend. A task unrelated to permissions should not load the full inner workings on permissions. A task that uses permissions should ideally load only high level info."

Cases: a task that only relied on a component read its whole spec (2026-11-15); in five briefs dry-run by fresh agents, about a quarter of each brief was needed, and review checks were 40% of the bytes with 7% of their bullets applying; a fix worker or re-reviewer loaded the full docs for a round that needed a part of them (2026-11-22).

It costs a step that needs more having to fetch it: what it loads up front must say where the rest is.

## Questions it answers

- Should a task that only calls a component get its whole spec? No: its Summary (`uses:`); a task that changes it gets all of it (`spec:`).
- Should a long doc be split? Only when most agents that load it need part of it, along who reads it. A long doc few agents load is left alone.
- Should every flag of the CLI be in the docs, in case? No: the help text holds it, and the docs name the basic commands (`2026-10-31-the-cli-documents-itself`).
- Should an agent get less than it needs to save tokens? No: a step that has to rediscover what it wasn't given costs more turns than the lines saved.
