---
title: Records let agents act consistently and answer their own questions, and keep why things are the way they are
status: proposed
date: 2026-11-15
areas: [sdd]
supersedes: []
amends: []
---

# Records let agents act consistently and answer their own questions, and keep why things are the way they are

## Rule

ADRs, business rules, specs and principles exist so that agents working in different sessions act the same way, and so that an agent unsure how to proceed finds the answer in them instead of asking. Where it helps, they keep history: why something was built the way it is, whether for a reason that still holds or as a shortcut that is now tech debt.

## Why

The user: "the intention for ADRs, rules, etc is to make agents be consistent and be able to self answer questions because the rules should provide that guidance. We also attempt to store history where it makes sense, so agents can understand why things were built the way they are (maybe there's a reason, maybe it's just tech debt, etc)". And on business rules: "the rules should be general guidance for the agent when it is not sure how to proceed. For example, I could add an ADR to specify that 'external calendars should remain in sync with ours' so questions like 'if the user cancels on our site, should the gcal be updated too?' are self responding."

Agents start from nothing each session: what isn't recorded is re-decided, differently, or asked. History that is never read is cost (`2026-11-15-agents-read-as-little-as-their-step-needs`), so records keep the reason, not the narration.

## Questions it answers

- A worker finds code that looks wrong: fix it, or keep it? Look for the record that explains it; a reason that still holds keeps it, a recorded shortcut is tech debt to fix in its own task.
- Should a record state what it is for, or only what was chosen? What it is for first: a worker with only the mechanism can't tell whether a new case falls under it.
- Should every past attempt be kept in the record? No: the alternatives rejected and why, in a line each; git has the rest.
- Should a question be asked when a rule answers it? No: the rule's answer is the user's, already given.
