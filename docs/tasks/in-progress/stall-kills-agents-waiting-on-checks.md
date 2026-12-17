---
title: An agent waiting on a long check is stopped as stalled, and its second try isn't told it is one
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-17T07:43:33-03:00 axel.lijdens@gmail.com 60196e run=axel-Precision-5570:all
---

## Goal

The driver stops an agent as stalled when its worktree and output haven't changed for 30 minutes (`orchestrating.md`, "an agent whose worktree and output haven't changed for 30 minutes is taken as stalled, typically on a command waiting for input"). An agent running a repo's full check suite, which can queue behind other suites on a machine-wide lock and then run for 10+ minutes, changes none of what the stall signature watches, so it is stopped mid-check, retried, stopped again, and the task is dropped with its work done. A stall must mean an agent that is doing nothing, not one waiting on a process it started. And the second try, which already runs in the first's worktree, must be told it is a second try and why the first ended.

Found on 2026-12-16 in turnos run `all-3`: `link-create-confirmation-shows-preset-options` (30 files changed), `notice-text-catalog-only` (37 files) and `notices-reference-booking-or-calendar` (62 files) were each dropped with "the worker agent stalled: no change in its worktree or output for 30 minutes, twice". Each worker was waiting on `make check-docker`, queued behind other runs' suites on the heavy-checks lock.

## Acceptance criteria

- An agent with a live descendant process (a check, a build) and no output or worktree change isn't stopped at the 30-minute limit; it is stopped once it has had neither output nor a live descendant for 30 minutes, or at a longer hard cap (e.g. 2 hours) with a live descendant, whichever comes first. The cap is a named constant.
- An agent with no live descendant and no change for 30 minutes is still stopped, as today.
- The second try of a step (after a stall, or an end without a usable report) gets a prompt line saying it is the 2nd attempt, why the first ended (from `failed_attempt`), and that the worktree holds its work: the commits since `origin/main` and the count of uncommitted files, to continue from.
- `role-worker.md` (and the fix role, if it runs checks) says to run checks in the foreground and not to end the turn while a check runs.
- `orchestrating.md` lines on stalls and the second try ("An agent whose worktree and output haven't changed..." and "tried once more") say what they do now.
- Tests in `test_orchestrate.py`: an agent with a live child and no output isn't stopped at 30 minutes and is stopped at the cap; one with no child is stopped at 30 minutes; the second worker attempt runs in the same worktree and its prompt names the attempt and the first's failure.

## Notes

- Line numbers below are of `ai-workflow/features/sdd/bin/sdd-orchestrate` at `bd38ff4`. The stall check is `signature`/`reap` (around 1188-1212): it watches the log's size, HEAD and `git status`. Agents start with `start_new_session=True` (around 220), so their process session id is the agent's pid: live descendants can be found through `/proc` by session id. An alternative is adding the session's CPU time to the signature; the live-descendant rule is simpler.
- The retry is in `advance` (around 1401-1406), which re-sends the same prompt in the un-reset worktree; `failed_attempt` (around 1246) records why. In all-3 both second workers found and continued the first's commits only because they looked around.
- The resume design this belongs to is in `dropped-task-work-kept-and-resumed`; this task stands alone and needs none of it.
