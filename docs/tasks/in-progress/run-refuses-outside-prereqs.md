---
title: A run refuses tasks that wait on prerequisites outside it, unless told to allow them
areas: [sdd/orchestrate]
after: [held-tasks-of-ended-runs-adopted, named-targets-run-despite-needs]
arch: []
rules: [2026-10-31-the-user-owns-the-decisions]
spec: [sdd-orchestrate]
claimed: 2026-12-10T14:25:16-03:00 axel.lijdens@gmail.com 748c0f
---

## Goal

A run given a task that waits on a prerequisite the run won't do itself can't finish that task. Today it starts anyway, waits, and only says so in its end report ("never started: waits on …"), often hours later. Starting or adding such a task now fails right away in the user's terminal, naming what is missing. `--allow-outside-prereqs` lets it through when the user means it, for example when another run is about to finish the prerequisite.

```
$ sdd orchestrate start --merge low c
error: c waits on prerequisites outside the run:
  a: todo, not in the run (name it too, or use --target c)
  e: skipped for its needs (user) (name it too)
  d: in progress, belongs to run all-3, which is going (wait for it, or pass --allow-outside-prereqs)
or pass --allow-outside-prereqs to start anyway
```

## Acceptance criteria

- **What's outside.** A prerequisite of a given task is outside the run when it's unfinished (in the closure `sdd ready --for <task>` prints) and the run won't work on it. That is the case when:
  - it isn't in the run's scope (tasks given in the same command count as in scope; with targets, a target's closure is in scope);
  - the run would skip it for its `needs`: it has `needs` and the user didn't name it (a positional slug, a target, or an `add`, as `named-targets-run-despite-needs` defines it), whether or not it is in a target's closure;
  - it's in progress and the run would leave it to whoever has it: a going run, a session's claim, or another host's lock. This is the same call `held_outside` makes.

  A prerequisite in progress that the run would take on itself isn't outside: one an ended run left (as `held-tasks-of-ended-runs-adopted` adopts it), or, when an ended run starts again by its name, one of its own tasks. The same holds through every level of prerequisites.
- **Where it's checked.** `sdd orchestrate start` with slugs or `--target`, and when it starts an ended run again over its stored scope (the flag isn't stored: each start checks again, since main may have changed); `sdd orchestrate add`, against the run's scope as its `run.json` has it plus the tasks added (in a run with targets the added tasks are targets, so their closure is in scope, and a prerequisite in it is outside when it is skipped for its `needs` or in progress elsewhere). A start or add that fails changes nothing: no run state (the run's directory included, when this start created it), worktree or control request is left behind. A run started with no slugs and no targets isn't checked.
- **The error** lists each given task with its outside prerequisites, why each is outside, and only the remedies that start it for that reason: not in the run, name it in the same command or target the task; skipped for its `needs`, name it; in progress elsewhere, `held_outside`'s text saying who has it, and waiting for them or `--allow-outside-prereqs`, since naming or targeting it doesn't take it from whoever has it. It names `--allow-outside-prereqs` last for all of them. A test pins that a prerequisite in progress elsewhere gets no "name it" or `--target` suggestion. With that flag, the command goes on as today, and the run's report lists those tasks as never started, as it already does.
- Tests: start and add refused for a todo prerequisite not given, and for one a going run has; accepted when the prerequisite is given in the same command, when it's in progress and left by an ended run, and with `--allow-outside-prereqs`; a target whose prerequisite a going run has is refused; an `add` to a run with targets is refused when the added target's closure has a prerequisite with `needs` nobody named; a refused start leaves no run state behind and doesn't make the next start of the same tasks pick another run name.
- `orchestrating.md` ("Tasks", "Adding tasks") and the spec `sdd-orchestrate` ("A run's scope is the user's") say that a run refuses tasks it can't finish on its own unless the user allows it, with a `Why:`.

## Notes

- A start is checked in `Driver.start` (`ai-workflow/features/sdd/bin/sdd-orchestrate`), next to its "not tasks on main" check, inside the `try` whose failure path removes the worktree it created. That covers fresh and stored scopes, and it runs in the user's terminal, since `--detach` detaches only after it. `cmd_start` creates the run's `Store` (and its directory) before that, so a failed start removes the directory too when it created it. `free_name` counts it, so a leftover renames the next start. An add is checked in `cmd_add`, which already checks the slugs against main in the user's terminal ("so a typo fails in the user's terminal"), before it writes the control request. `run_covers` gives it the run's scope from its state, and `sdd_json(repo, "--main", "ready", "--for", slug)` gives the closure.
- Rule `2026-10-31-the-user-owns-the-decisions`: the run doesn't silently take scope it can't finish. The flag is the user's explicit choice, never something an orchestrating session adds by itself.
- An open question that blocks a task isn't a prerequisite; it isn't checked here.
