---
title: A target the user names runs whatever its needs, and a needs-skipped prerequisite of a target is reported
areas: [sdd/orchestrate]
after: [held-tasks-of-ended-runs-adopted, ended-run-tasks-survive-restart]
arch: []
rules: [2026-10-31-the-user-owns-the-decisions]
spec: [sdd-orchestrate]
claimed: 2026-12-10T13:07:07-03:00 axel.lijdens@gmail.com e52a9d
---

## Goal

A task the user names in a run's command runs whatever its `needs`: naming it is the user saying they'll provide what it needs. That already holds for positional slugs and for `add` in a run without targets, but not for targets. A target marked `needs` is skipped forever, `add` in a run with targets doesn't count as naming, and no notice says so. Seen 2026-12-10: run `unseen-beside-doc` never picked its target `circle-hover-preview` (`needs: [user]`), and `wait` never returned (`sdd-orchestrate-target-with-needs-never-starts.md` at the user's repo root).

## Acceptance criteria

- A target counts as named, wherever it comes from: `start --target`, `targets`, `add` in a run with targets, and a stored target when an ended run starts again by its name. Its own `needs` don't skip it. Tests: a target with `needs` is picked under each of `--target`, `targets` and `add`; a task with `needs` in a target's closure that nobody named is still skipped.
- A run with targets tells the user when a target is held up by tasks in its closure that are skipped for their `needs`, at any depth (the closure's `stuck` reasons, which `check_targets` already fetches). It sends one blocking notice per target and set of such tasks, naming each with what it needs. The notice isn't repeated while the set stays the same. A target that is paused, outside the run or reached gets none, since its own notice already says what holds it.
- The remedy the notice gives depends on whether the run goes on:
  - while other work keeps the run going: `sdd orchestrate add <task> --run <run>`, which makes the task a target and so named;
  - when nothing else can move, the run ends as spec `sdd-orchestrate` says, and the notice comes with the end. It gives the restart that names the task: `sdd orchestrate start --detach --run <run> --target <its targets> <task>`, since the flags given replace the stored ones.

  Tests:
  - the notice is pinged once and not repeated on the next refresh;
  - with another target in flight, `add` of the task clears the hold and the task is picked;
  - with nothing else in flight, the run ends and the notice gives the restart command.
- No `needs` reason is shown for a named task: not in the report's "Skipped for their needs" section, and not in a target's "Held up by" line. Both are built from `status()`, which also lists closure tasks that aren't ready with their `stuck` reasons, so `status()` drops `needs` reasons for named tasks too. A test shows a target with `needs` absent from both.
- `orchestrating.md` says a named task runs whatever its `needs`, in "Inputs" (Tasks and Targets) and "Adding tasks" (a bullet under "While it runs"), with the notice in the "Targets" bullet. Spec `sdd-orchestrate` states it once in "A run's scope is the user's", with a `Why:` citing the 2026-12-10 run.

## Notes

- `named` is built in two places, `candidates` and `report_never_started` (`bin/sdd-orchestrate`), from `settings["slugs"]` and `run["added"]`. Add `settings["targets"]` to it in one helper both use, and in `status()`. That covers `--target`, `targets`, `add` in a run with targets (which writes `settings["targets"]`) and a restart (which rebuilds the targets from the stored settings).
- The notice belongs in `check_targets`, next to its other per-target notices. It records the set it last named in the target's info, as `seen` and `outside` do. Take the tasks from the closure's `stuck` reasons, not from `candidates`: `candidates` credits a task shared by two targets only to the first, and only lists ready ones.
- `refresh` runs `check_targets` before the end check, so a notice and the run's end can come in the same pass. That is why the remedy depends on whether the run goes on.
- `run-refuses-outside-prereqs` comes after this task and uses the same definition of named to decide what a run would skip for its `needs`.
