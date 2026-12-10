---
title: A PR waits for the user's review only where they asked to review that work or agents can't verify it
status: accepted
date: 2026-12-09
areas: [sdd/planning, sdd/orchestrate]
supersedes: []
amends: []
---

# A PR waits for the user's review only where they asked to review that work or agents can't verify it

## Rule

A task's PR waits for the user's review, whatever its risk and the run's merge policy, when the user asked to review that work, or when agents can't verify what it must deliver (no access to the system it runs on, nothing they can run to test it). Everything else merges by risk and review areas. Wherever sdd lets an agent ask for the user's review, its guidance (docs, skills, CLI help) says this.

## Why

The user wants to be involved where they choose to be, or where nobody else can check the work: "tasks where the user asked to be involved (like a very critical component, UI changes, etc) or that the model suggests because it can't decide on its own (like something they cannot test, a system they don't have access to, etc)". Each such task blocks an autonomous run, so it "should not be abused": "unless the user asks to be involved, the model should use it with caution, where strictly necessary". It costs the user's attention and a run waiting on them, which the goal's autonomous runs exist to avoid.

## Questions it answers

- A UI change the planner finds risky, which agents can test? No user review: how risky a PR is goes into the reviewer's risk level and the merge policy.
- A task that calls a payment provider's sandbox the agents can reach? No: they can verify it.
- A deploy script for a cluster agents have no access to? Yes, saying what the user checks.
- May the planner mark a task on its own judgement? It proposes it with its reason and the user agrees in the session; it is never set silently.
