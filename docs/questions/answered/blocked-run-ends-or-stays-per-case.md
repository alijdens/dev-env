---
title: Does a run stay or end when its remaining tasks are held, skipped for needs, in progress elsewhere, left to you or dropped, or over budget?
tasks: [blocked-run-waits-and-alerts]
arch: []
rules: []
blocks: [blocked-run-waits-and-alerts]
asked: 2026-12-17
answered: 2026-12-17
---

## Question

When nothing of a run's own can move and the only tasks left undone are in one of the cases below, does the run stay (blocked, alerting every 30 minutes) or end with a report? One answer per case:

1. **Held on a question**: the run's own PR, or one it waits to take on.
2. **Skipped for its `needs`**: a task nobody named, marked as needing a credential or the user.
3. **In progress with someone else**: a named task or a target that another run or session claimed.
4. **Left to the user, or dropped**: an approved PR above the merge policy's risk, one past a limit, or a task whose agents failed.
5. **Never started because the budget is spent.**

Options:

- **A. All five stay**, as the criterion is worded: a run ends only when every task is done or the user stops it.
- **B. All five end**, as PR #90 has it: only a task the run would start itself (todo, tech-debt or bug) keeps it going.
- **C. 1, 2 and 3 stay; 4 and 5 end** (suggested). The first two are the cases the criterion names. 3 waits on work elsewhere, like the case that prompted the task. In 4 the run has finished its part, and 5 is a limit the user set.

## Context

The review of PR #90 raised this (round 1, finding 1). The criterion "When a run ends" of `blocked-run-waits-and-alerts` says a run "ends only when every task in it is done, or when the user stops it", and that one whose remaining tasks can't start "(behind prerequisites outside it, held questions, `needs`) stays". The PR narrowed that to B and reworded the spec `sdd-orchestrate` ("A run's scope is the user's") to match. The criterion is the user's, so the choice is too (rule `2026-10-31-the-user-owns-the-decisions`).

The code is in `ai-workflow/features/sdd/bin/sdd-orchestrate`: `finish_if_done` and `blocked_on`. Whatever the answer, a todo task *behind* one in cases 1 to 4 already keeps the run going.

What staying or ending means in each case:

1. Staying, the run takes the PR on itself once the question is answered, as it already does while other work keeps it going. Ending, the PR waits until a run covering it is started (spec, "A task an ended run left in progress is the next covering run's").
2. Staying, a run over every task never ends while the backlog has one task with `needs`, until the user adds or finishes it. Ending, the report lists it under "Skipped for their needs".
3. Staying, the run has nothing to do once the other one finishes, but takes the task if it is released. `docs/orchestrating.md` ("Inputs", Targets) already says that for a target in progress outside the run "the run waits for it to be done", which B contradicts.
4. Staying, a run with the default `--merge none` (`docs/orchestrating.md`, "Inputs") stays after its work is over, alerting every 30 minutes until the user merges every PR. In return it would take a dropped task again once it is re-planned.
5. Staying, the run can't start anything more, so `--budget` would no longer bring it to an end.

Assumed meanwhile: the PR keeps B, pinned by `test_a_named_task_in_progress_outside_the_run_ends_it_and_the_run_says_who_has_it` and `test_a_run_over_every_task_whose_only_one_left_is_skipped_for_its_needs_ends_reporting_it_as_skipped`. Another answer changes `finish_if_done` or `blocked_on`, those tests, the spec and `docs/orchestrating.md`. If B or C is chosen, the criterion in the task file needs the same rewording.

## Answer

A. All five stay: a blocked run keeps alerting until the user unblocks it or explicitly stops it. A run ends only when every task in it is done or the user stops it, as the criterion says, so the task file keeps its wording. PR #90 changes `finish_if_done` and `blocked_on`, the two tests above, the spec and `docs/orchestrating.md` to match. In case 5, `--budget` stops new picks but no longer ends the run.
