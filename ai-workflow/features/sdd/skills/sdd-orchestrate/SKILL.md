---
name: sdd-orchestrate
description: >-
  Launches an orchestrated run of the project's task workflow backlog and watches it: the `sdd orchestrate` driver takes ready tasks end to end with worker and reviewer agents (claim, implement, review, fix, approve and, depending on the merge policy, merge) in the background, and this session tells the user when the run needs them.
  Use when the user invokes /sdd-orchestrate or asks to orchestrate or autonomously work through the tasks of a project that uses the task workflow.
---

# Orchestrating a Run

The driver runs the loop and its agents in the background and outlives this session; this session launches it and relays what `sdd orchestrate wait` reports. Don't dispatch workers or reviewers yourself, and don't load `dispatch.md`, the role files, `working.md`, `reviewing.md` or the planning docs.

## Inputs

`/sdd-orchestrate [concurrency] [merge=none|low|medium|high|all] [approve=yes|no] [review=<area>...|none] [model=<model>] [for=<slug>...] [slug...]`, or the same in words (e.g. "orchestrate with 3 workers, merge up to medium risk, without approving", "orchestrate the fastest path to <slug> on opus", "merge everything but leave me the UI PRs"). Defaults: concurrency 1, merge `none`, approve `yes`, the repo's review areas and models, the tasks on main when the run starts, no target. `review=` names the areas whose PRs the run approves and leaves to the user instead of merging (`--review-area`): it replaces the repo's for this run, and `none` clears them. `model=` sets the model of workers and reviewers (`--model-default`); a model for light tasks or late rounds, asked in words, is `--model-light` or `--model-stronger`. What each input means, and its flag: [orchestrating.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/orchestrating.md), "Inputs".

Invoking this skill is the user's explicit authorization, under the general "never merge PRs unless authorized" rule, for the run to merge claim and release PRs and the implementation PRs the merge policy allows, to ship the planning changes `orchestrating.md` has the run make (scope changes, held questions), and to create worktrees for the run. It authorizes nothing beyond that.

## Steps

1. `sdd root` must succeed; if it fails, the project doesn't use the workflow: say so and stop.
2. `sdd orchestrate status` shows the runs going; runs can share the repo, so one going doesn't stop a new one. An unfinished run whose driver isn't running resumes with `sdd orchestrate start --detach --run <name>`: when it covers what the user asked for, offer that instead. The same command on an ended run's name goes on over the same tasks with the same settings, for instance once its held questions are answered; flags given replace them.
3. Confirm the inputs in one line, as the `sdd orchestrate start --detach ...` command they become (task slugs before `--review-area`, which would read them as areas); if the merge policy is unclear, ask. The line always states the run's review areas, also when they are the repo's (`review_areas` of `sdd config --json`) or none: "PRs in web/ui wait for your review", "no area waits for your review". When the start or an `add` fails because a task waits on prerequisites outside the run, show the user its error and let them choose a remedy it gives; add `--allow-outside-prereqs` only when they ask for it.
4. Run it, and report in a few lines the run's name, its progress page, and the commands that steer it, each with `--run <name>`: `status`, `stop` (`--now`), `pause <slug>`, `targets <slug>...`, `continue <target>`, `concurrency <n>`, `add <slug>...`, `report`; and `rework <slug> -m "<finding>"`, which sends a PR left to them back with their review, for a run over that task to take on. `add` takes tasks into the run going, e.g. one the user just planned; run it only when the user asks for it, never on your own initiative to keep a run going. A scope change or an answer goes to main as usual (`orchestrating.md`, "While it runs").
5. Run `sdd orchestrate wait --run <name>` as a background command your harness wakes you for when it exits (in Claude Code, `run_in_background`), and end the turn. When it wakes you:
   - exit `3`, the run needs the user: tell them what it printed, in a few lines, and what the decision is. Don't make it for them: answering a question, merging, closing or releasing is theirs. Then run its `next:` line, in the background again. A notice that the run is blocked (or still blocked) lists what holds each of its tasks: check whether that is still moving (`sdd orchestrate status` of the run that has a prerequisite, a question waiting for an answer) and tell the user whether the run only needs to wait longer or something needs them, and what moves it (`orchestrating.md`, "A blocked run"). A run doesn't end until every task in it is done: when nothing left is worth waiting for (its budget is spent, only PRs left to the user remain), tell them `sdd orchestrate stop --run <name>` ends it, and don't stop it yourself.
   - exit `4`, the driver stopped without ending the run: the first time, run its `resume:` line and then its `next:` line, and tell the user, with the log lines it printed. A second time, tell the user and stop watching.
   - exit `0`, the run ended: give the user the gist of `sdd orchestrate report --run <name>`.

   Without a way to be woken, skip this step: the driver's pings (desktop, `SDD_NOTIFY_URL`) are the signal.
