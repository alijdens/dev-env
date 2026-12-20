---
title: A resumed attempt learns of its closed PR only from this machine's run records
areas: [sdd/orchestrate, sdd/hosting]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-20T14:51:01-03:00 axel.lijdens@gmail.com 0fa972 run=axel-Precision-5570:all-2
---

## Goal

`dropped-task-work-kept-and-resumed` asks that a worker resuming a branch whose PR was closed unmerged be told that PR's number. The driver (`resume_lines` in `ai-workflow/features/sdd/lib/sdd/orchestrate.py`) takes the number only from this machine's run records (the `kept` record, else the task's `pr`), because the host interface has no verb that lists closed PRs: `pr-find` (`docs/hosting.md`) prints only open ones. A branch pushed from another machine, or by a run whose state is gone, resumes with no PR line, so the worker opens a new PR without knowing the old one and its reviews. Found in the round-1 review of PR #86 (finding 5).

## Acceptance criteria

- The host interface can list the PRs of a head branch including closed ones (a new verb, or an option of `pr-find`), in `hosting.md` and the `github` host.
- A resume whose run records name no PR looks it up on the host by the task's branch, and the worker's prompt names a closed unmerged one as it does today for a recorded one.
- Test: a branch pushed from another clone, with a closed PR on the fake host, resumes with the "Its PR #<n> was closed without merging" line.

## Notes

- A host script written for another host (`sdd-host:` other than `github`) lacks the new verb: the lookup must treat its failure as "no PR known", as today.
