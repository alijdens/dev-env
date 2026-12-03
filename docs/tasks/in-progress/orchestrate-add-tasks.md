---
title: Tasks can be added to a run while it runs
areas: [sdd/orchestrate]
after: []
arch: [2026-11-28-a-deterministic-driver-runs-orchestration, 2026-11-25-runs-share-a-repo-through-git]
rules: [2026-10-31-the-user-owns-the-decisions]
spec: [sdd-orchestrate]
claimed: 2026-12-03T18:15:26-03:00 axel.lijdens@gmail.com ee7968
---

## Goal

The user can add tasks to a run that is going, e.g. a task they just planned, instead of waiting for the run to end or starting another one. Adding is the user's command: tasks planning puts on main still don't join a run by themselves, so a run still ends (adr: `2026-11-28-a-deterministic-driver-runs-orchestration`, its last Decision bullet).

```
$ sdd orchestrate add new-thing other-thing --run all
asked run all to add new-thing, other-thing; it takes them at its next pass
```

## Acceptance criteria

- `sdd orchestrate add <slug>... [--run NAME]` adds the tasks to the run as its start command would have: in a run started with targets they become targets, after the existing ones in priority order, each with the unfinished tasks it waits on; in a run started with named tasks, or over every task, they join its task list, and their `needs` don't skip them, as for tasks named at start.
- A slug that isn't a task on main fails the command in the user's terminal, before anything reaches the run; a finished run is refused, as by the other control commands, and so is a run that is stopping. Two adds before the driver's next pass both land.
- The driver applies the addition against a fresh view of main, so a task planned a moment ago is found: it refreshes first, and applies a pending `targets` before a pending `add`. It posts one notice of what it added. A task that is already done, already in the run's scope, or in progress outside the run (including a PR held or left to the user by another run) is not added, and the notice says why. A todo task another run also covers is added: the claim decides which run takes it (`2026-11-25-runs-share-a-repo-through-git`).
- An added target's re-plan limit counts from when it was added (its baseline is its closure then), as for `targets`.
- Added tasks count against `--budget` like any pick; once the budget is spent the notice says the added tasks won't start.
- Once added, a task is the run's own: a hold it gets, an answer to that hold and a `rework` sent for its PR are taken on as for a task named at start (a test pins the rework case).
- In a run over every task, `status` (text and `--json`) and the report list the tasks new on main with the `add` command that takes them in, under a heading that no longer says they wait for the next run; added tasks no longer appear there.
- `orchestrating.md` ("Inputs" on Tasks, "While it runs"), the `sdd-orchestrate` spec ("A run's scope and its end are fixed", restated: the run's scope is the user's, grown only by their command) and the `sdd-orchestrate` skill's list of steering commands describe `add`. The skill says the session runs `add` only when the user asks for it, never to keep a run going on its own initiative.
- Tests cover each criterion above through the driver's tick and the command, as the existing `targets` tests do.

## Notes

- Model it on `targets`: the command writes to the run's `control.json` (`control_cmd`, `set_targets` in `ai-workflow/features/sdd/bin/sdd-orchestrate`), and `Driver.apply_control` applies it and takes it off. `apply_control` returns early when nothing it knows is pending: extend that check. `add` appends to a list in `control.json` rather than replacing it, and prints its line, which `control_cmd` doesn't.
- `apply_control` runs before `refresh()` in `tick()`, on the view of main from the last refresh: `targets` has the same blind spot for a just-planned target (it is "left out"). Applying both after `load_data` in a refresh fixes it for both.
- Scope lives in `run["targets"]` (target → baseline closure, paused, reached) or `run["allowed"]` (the task list); `covers()` and `candidates()` read them, so extending the right one is what a pick and a rework need. `run_covers` reads the same saved state for `rework`. Keep added named tasks in the run state (e.g. `run["added"]`) for `candidates()`'s `needs` exemption, not in `settings["slugs"]`: `status()` reads an empty `settings["slugs"]` as "a run over every task".
- Check the slugs against main from the command with `sdd --main list` (the user's checkout may be behind), as `cmd_rework` reads main; in local mode, where `--main` fails, with `sdd list`. It lists done tasks too: the driver refuses those.
- `new_on_main` in `Driver.status` is what `--json` and the report list for runs over every task; `print_status` doesn't print it yet.
- Removing tasks from a run is out of scope; `targets` still replaces a target run's targets.
