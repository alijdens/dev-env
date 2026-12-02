---
title: Docs say why, and what at a high level; the code has the details
status: proposed
date: 2026-11-15
areas: [sdd]
supersedes: []
amends: []
---

# Docs say why, and what at a high level; the code has the details

## Rule

Docs, records and specs keep what stays true: the intent, the choice, the contract others rely on, and what the code can't say. They name a thing in the code only when that thing is the contract. This holds for the workflow's own docs and for what it asks projects to write.

## Why

The user: "we are polluting with too much documentation that states things that already happen in the code instead of explaining why or what at a high level. For details we already have the code, doc should explain rationale so it can be used to answer future questions." And: "if the doc is really outdated and does not add anything, let's just delete it".

A doc that restates the code is read by every agent that loads it and is wrong after the next PR. In one project (2026-11-15), specs narrated job names, conditions and error codes, records listed lint rules and file allowlists, and both needed corrections as the code moved; answers and implementation PRs recorded details as decisions (the key a word is looked up under, a log file's size).

It costs a reader having to open the code for the details.

## Questions it answers

- Should a spec list the endpoints and their error codes? No, unless that list is the contract others build on.
- Should a detail decided in a PR become an ADR? No: it is the code, a line in a spec where a reader needs it, and the PR description. "No record" is a normal outcome.
- Should an outdated record that adds nothing be kept, marked as no longer in force? No: delete it; done work keeps its name as history.
- Should a decision's reason be left out because the code makes the choice obvious? No: the reason is what the code can't say.
