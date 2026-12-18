---
title: sdd accept with a bad name writes the names before it and reports only the error
areas: [sdd/records]
after: []
arch: []
rules: []
claimed: 2026-12-18T20:55:12-03:00 axel.lijdens@gmail.com 4d04ec run=axel-Precision-5570:orchestrate-change-concurrency
---

## Goal

`sdd accept a b typo` marks `a` and `b` accepted, then fails on `typo` and prints only `sdd: unknown architecture decision or business rule: typo`. The user reads it as nothing changed, and running it again with the name fixed fails with `a is accepted, not proposed`. An `accept` with a name it can't accept (unknown, without frontmatter, or not proposed) changes nothing, as `retire` and `unlink` already behave.

Raised by Cursor Bugbot on PR #109 and confirmed on main. It came with the move of `sdd` into `lib/sdd`: the old script printed `accepted <name>` after each write.

## Acceptance criteria

- `sdd accept` checks every name before writing any: when one fails, no record changes and the error names it.
- A test fails when `sdd accept <proposed> <unknown>` leaves the proposed record accepted.

## Notes

- `accept` in `ai-workflow/features/sdd/lib/sdd/ops/planning.py` checks and writes one name at a time; `retire` and `unlink` in the same file check all names first, the shape to follow.
