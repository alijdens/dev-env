---
title: An answered held PR takes the next free slot ahead of new picks
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-11T12:02:48-03:00 axel.lijdens@gmail.com e8f821 run=axel-Precision-5570:answered-hold-takes-next-free-slot
---

## Goal

A PR held on a question goes back to work in the first slot that frees once the question is answered on main, before the run picks a new task. Today, while ready tasks remain, it never does: the answer is taken up only at a refresh, and only when a slot is free at that moment, but every freed slot is refilled with a new pick in the same pass that freed it, so the next refresh always finds the slots full. The PR waits until the queue is empty, which can be hours.

`orchestrating.md`, "Held PRs", step 3 (`ai-workflow/features/sdd/docs/orchestrating.md:79`) and the spec `sdd-orchestrate` ("The answer to a held PR's question is looked for on every refresh, so one that lands mid-run is taken up") say a fix worker gets the answer once it lands; nothing says it waits behind new picks.

Seen in a run at concurrency 2 with 8 ready tasks queued: two PRs were held on questions both answered on main at 11:38Z, and `sdd questions` in the run's orchestrator worktree showed them `answered`. Over the next 1h40m every merge was followed by a new pick 10-13 s later (11:45:34 merge, 11:45:47 pick; 12:27:17, 12:27:30; ...; 13:19:02, 13:19:14), and no fix worker went to either held PR.

## Acceptance criteria

- Once a held PR's question is answered on main, the PR takes the next slot that frees, ahead of any new pick, whether the run held it itself or adopts it from an ended run. With several such PRs, each takes a slot before any new task does.
- A slot freed by a merge, a hold or a drop counts: the PR doesn't wait for the next timed refresh to find a free slot.
- The run still never exceeds its concurrency, and a stopping run takes nothing on.
- Tests, each with ready tasks competing for the freed slot:
  - a run at its concurrency, with ready tasks left, holding its own PR on a question that gets answered: when a running task's PR merges, the held PR gets a fix worker with the answer and no new task is picked in that pass;
  - the same for a PR an ended run left held on a now-answered question (what `test_a_run_at_its_concurrency_takes_on_an_ended_runs_answered_hold_only_once_a_slot_frees` covers today, but with another ready task planned).

## Notes

- Code (`ai-workflow/features/sdd/bin/sdd-orchestrate`):
  - An own held PR resumes only in `check_task_on_main` (line 980: `if q and self.questions.get(q, {}).get("state") == "answered" and len(self.in_flight()) < self.settings["concurrency"]:`, resuming at 981-999 with the notice "question … is answered; a fix worker takes the PR on"). It is called only from `refresh` (952-953), which `tick` runs when `REFRESH_SECONDS` (120, line 42) have passed or `last_refresh` was cleared (735).
  - `tick` runs `refresh` (737), `reap` (742), `check_merge` (745), `advance` (749), then `fill_slots` (753). `merged` clears `last_refresh` (1572), but `fill_slots` (1677-1706) in that same pass picks new tasks until the slots are full and never looks at answered holds. `loop` (1996-2007) wakes within `POLL_SECONDS` (5) of an agent ending, so a slot freed by an agent is also refilled before the next refresh. `in_flight` (705-706) counts every task neither final nor held.
  - Adopted PRs have the same gap: `adopt_one` returns `("waits", "for a free slot")` when the run is at its concurrency (467-468), and `adopt` records those in `slot_waits` (456-457), which only `finish_if_done` reads (1912), once nothing is left to pick.
  - `finish_if_done` (1906-1909) already clears `last_refresh` for answered holds, but only once no agent is running.
- One possible fix: have `fill_slots` resume answered own holds and take on the PRs in `slot_waits` before it picks new tasks.
- The existing test (`ai-workflow/features/sdd/tests/test_orchestrate.py:1570`) passes because only the held PR competes for the slot `c` frees.
- Unrelated to a run not adopting a held PR at all for lack of a link to its question: here the run knows the question is answered and only lacks a free slot when it looks.
