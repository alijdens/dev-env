---
title: A run's concurrency can be changed while it runs
areas: [sdd/orchestrate]
after: []
arch: [2026-12-01-run-settings-default-per-repo-chosen-per-run]
rules: []
uses: [sdd-orchestrate]
claimed: 2026-12-18T20:46:12-03:00 axel.lijdens@gmail.com 688701 run=axel-Precision-5570:orchestrate-change-concurrency
---

## Goal

The user can change how many tasks a run has in flight while it runs, instead of stopping it and starting it again with `--concurrency`. Concurrency is just a number the run picks against: raising it lets the run take more tasks at once, and lowering it stops nothing, so no new task takes a slot until enough of those in flight have ended.

```
$ sdd orchestrate concurrency 3 --run all
asked run all to run 3 tasks at once (now 1); it applies it at its next pass
```

- **Raising** it: at its next pass the driver posts a notice ("concurrency 3, was 1") and fills the new slots with ready tasks, as a start with that number would have.
- **Lowering** it: no agent is stopped and no task is dropped or left to the user. A task in flight keeps its slot through all its rounds until it ends (merged, dropped, left to the user) or is held. No new pick, and no answered held PR coming back, takes a slot while the run has as many tasks in flight as the new number or more.
- The number is the run's setting from then on: it is saved with the run, so resuming it, or starting it again after it ends, keeps it (ADR `2026-12-01-run-settings-default-per-repo-chosen-per-run`: a run started again keeps what the user chose for it). `status` and the progress page show it, as they already show the setting.
- A run whose driver isn't running takes the change when it resumes. A finished run refuses it, as it refuses `targets` and `add`.

## Acceptance criteria

- `sdd orchestrate concurrency <n> [--run NAME]` asks a run going to use `n`, and prints what it asked and the value it replaces; `n` below 1 is refused with an error, and so is a finished run.
- The driver applies the request at its next pass, without waiting for its next refresh of main, takes it off the run's control file, and posts a notice with the new and old values.
- A test in `test_orchestrate.py` raises a run's concurrency from 1 to 2 with two ready tasks and one in flight: the next pass picks the second.
- A test lowers it from 2 to 1 with two tasks in flight and a ready task waiting: no agent is stopped, both tasks go on through their next steps, the ready task isn't picked while two are in flight, and it is picked once both have ended.
- A test shows the changed value kept by a resumed run (a new `Driver` over the same state) and by an ended run started again under its name.
- `orchestrating.md`, "Changing the run", and the `sdd-orchestrate` skill's list of the commands that steer a run name the new command.

## Notes

- Built like `targets`: `control_cmd(...)` in `ai-workflow/features/sdd/lib/sdd/orchestrate_cli.py` writes the request to the run's control file (see `set_targets` and the `targets` subparser). `going_run` already refuses a finished run.
- Don't route it through `CONTROL_ON_REFRESH`/`apply_control`, which wait for a refresh because they read main: concurrency needs nothing from main, so `tick` can apply it first, before `fill_slots` runs in the same pass.
- The setting is `Driver.settings["concurrency"]`, which is `run["settings"]` and saved in `run.json`; every check that limits picks already reads it on each pass (`fill_slots`, the slot check before a pick, and the retake checks of held and left PRs), so nothing else counts slots. `in_flight()` leaves out held tasks.
- `start --run <name> --concurrency N` on an ended run already replaces the stored value; check that the value changed mid-run is the one an ended run is started again with when no flag is given.
