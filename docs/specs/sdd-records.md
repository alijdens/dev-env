---
title: Records in the task workflow
areas: [sdd/records]
arch: [2026-10-31-git-synchronizes-concurrent-agents]
rules: [2026-11-15-records-let-agents-answer-their-own-questions, 2026-11-15-docs-say-why-the-code-has-the-details]
---

# Records in the task workflow

## Summary

The workflow's records are what a project decided and wants: ADRs (architecture decisions), business rules (what the product wants, stated generally), specs (what a component is and why) and principles, plus questions and ideas waiting on someone. Each says what it is for first, a decision reads as it stands in one place, and records are restated in place with the user rather than amended. The how-to is in `overview.md`, `planning.md` and `managing.md`; this spec keeps why it is shaped this way.

## A record says what it is for

An ADR opens with its Intent, and `sdd brief` prints it with the Decision; a business rule is a general statement with why and the questions it settles. A record states a default and the reasons to leave it; "never", "only", "always" and closed lists are kept for real invariants.

Why: in one project after a month (2026-11-15), `sdd brief` left out an ADR's Context to stay short, so workers had the mechanism without the purpose, couldn't tell whether a new case fell under it, and asked; each answer became a record. Planning then looked for rules as "what must stay true", which produced closed lists, named files and "never", each falsified by the next feature, and nowhere to write what the user actually wanted ("our calendar and theirs stay in sync"). Rejected: keeping the reason in Context only.

## A rule says what it costs and where it stops

A rule's Why says what it costs (storage, writes, calls to a provider, someone's attention), at least one of its questions is answered "no, that would be too much", planning asks the user where it stops, and a review flags a rule applied past what it is for.

Why: the first rule drafted under the new shape said access to a client's data by outsiders is recorded. The user agreed and added "we should be careful because auditing too much can be harmful (storage and DB writes)": as worded, it asked for a database write on every read. On notifications: "what I want is to make something usable and not annoying". Rejected: leaving proportion to each worker.

## Records are edited in place, and get no exceptions

An accepted record is changed in place when the user agrees; git keeps what it said before, and `sdd validate` warns that it changed. A case its wording doesn't fit is settled from its Intent; if the intent wants what the wording forbids, the record is restated. `--supersedes` is for a decision replaced by a different one; `--amends` remains only for existing data. A record that collected amendments is restated from what it is for, with the user, and a reviewer that didn't write it compares the result with the old text.

Why: the user: "if an ADR has many exceptions, it's a smell that it's wrong". In one project (2026-11-15), immutable records changed only by amending ones gave 197 ADRs in a month, 129 amending another and 22 carrying two to ten amendments after seven consolidations. One chain: a decision that page code reaches the API only through the hooks that report to the agent, then "the one exception", then a second, until the user said the rule had only ever been there so the agent could do what the page does. That sentence was the decision, never written down. A record consolidated by merging its amendments had eight again two days later. In every restatement so far, the reviewer found statements that were wrong or lost, so that step isn't optional.

## Not every decision is a record

The test for an ADR (hard to reverse, spans components, constrains later work, real alternatives) applies in planning, implementing and answering alike, and "no record" is a normal outcome. A record holding a detail is retired into a spec (`sdd retire --into`), or deleted when it is outdated and adds nothing (`sdd retire --delete`); done tasks keep its name as history. A feature spec is deleted once its feature is built.

Why: answers and implementation PRs recorded details as decisions, since the test was only in planning; retired records still piled up until the user said to delete the ones that add nothing.
