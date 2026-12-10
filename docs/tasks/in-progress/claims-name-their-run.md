---
title: A claim names the run that made it, and the runs' claims can be checked for orphans
areas: [sdd/orchestrate, sdd/cli]
after: [held-tasks-of-ended-runs-adopted, ended-run-tasks-survive-restart]
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-10T13:07:15-03:00 axel.lijdens@gmail.com 51a8dd
---

## Goal

When a run dies, the tasks it claimed stay in progress on main. Nothing says which run claimed them, so neither an agent nor the user can tell an orphaned claim from one a live run is working on. A claim made by a run's worker names that run, and one command lists the in-progress tasks with their run and whether that run is still active, so an orphan is found at a glance.

```
$ sdd orchestrate claims
landing-page   run all-6: running (PR #167)
reply-drafts   run today-follow-ups: ended → orphaned (PR #470)
sheet-scroll   run all-4: driver not running → orphaned (no PR)
other-host     run all-2 on laptop: can't check from here
foo            claimed outside a run
```

Seen 2026-12-09 (`sdd-orchestrate-start-on-finished-run-name-uses-defaults.md` at the user's repo root, "Follow-up"): after a restart, `reply-drafts`, `sheet-close-keeps-scroll` and `comment-button-squeezed-at-edge` were "in-progress outside any run on this machine", with nothing naming the run that had them. One of them was approved by a run that was then stopped, and nothing told the user it was waiting on them.

## Acceptance criteria

- **The claim names the run.** The driver starts every agent with `SDD_RUN=<host>:<run>` in its environment. `sdd start` run with it set ends the `claimed:` stamp with ` run=<host>:<run>`. Without it, the stamp is as today. Tests: a claim made with `SDD_RUN` set carries `run=`; one without it doesn't; the driver's agent environment has it.
- **`sdd orchestrate claims [--orphaned] [--json]`** lists every in-progress task on main (as `sdd --main` reads it in shared mode; the checkout in local mode) with the run that has it and a verdict. The run that has a task is the one its lock (`refs/sdd/owner/<slug>`) names when the lock exists, since a run that took the PR on from another one holds it. Otherwise it's the run the claim names. The verdicts:
  - `running`: that run's state on this machine is going (its driver is alive) and has the task in flight (not final);
  - `orphaned`: the run is on this host and nobody works on the task. Either the run ended, its driver isn't running, it has no state here any more, or it's going but left the task (held, left to the user, approved). The line says which, and names the task's open PR if there is one. When an open question blocks the task, it also names that question: the task waits for an answer, not for someone to pick it up;
  - `unknown`: the run is on another host, so this machine can't check it;
  - `outside a run`: neither the lock nor the claim names a run (claims made by a session, or before this task).

  `--orphaned` prints only the orphaned ones; `--json` prints `[{slug, run, host, verdict, why, pr, question}]`. Tests cover each verdict, including a task taken on by another run (the lock wins over the claim) and one a going run left to the user.
- **A run's own notices use it.** Where `held_outside` finds no run state on this machine for the task, it names the run from the lock or the claim instead of "outside any run on this machine", and says only what this machine can know: "claimed by run all-4, which has no state on this machine" for a run on this host, "claimed by run all-2 on laptop, which this machine can't check" for another host. It never says the run ended there; where local state exists, `held_outside` keeps telling a going run, a driver that isn't running and an ended run apart, as it does today. Tests: a claim naming a run on this host with no state here, and one naming another host, each get their text and neither says "ended".
- `orchestrating.md` documents `claims` in a line, and `working.md` (where it describes the `claimed:` stamp) mentions `run=`. The spec `sdd-orchestrate` gets a short section of its own, "A claim names its run": a run's claims name it, so an orphaned claim can be told from a live one, with a `Why:` citing the 2026-12-09 restart.

## Notes

- The stamp is built by `claim_stamp` (`ai-workflow/features/sdd/bin/sdd`). It must stay unique per claim: `own_claim` matches the whole stamp, so the `run=` part is appended to it, not swapped for the random part.
- Agents are started by `ClaudeRunner.start` (`ai-workflow/features/sdd/bin/sdd-orchestrate`). It passes no `env` today, so the variable is added to a copy of `os.environ`. The runner doesn't know the run's name: `cmd_start` has it and can pass it to the runner's constructor. The host part is `socket.gethostname()`, as `take_owner` uses for the lock's message, so a claim and a lock name a run the same way (`<host>:<run>`, split with `rpartition(":")` as `rework_taker` does). The tests' fake runner replaces `ClaudeRunner`, so the environment test runs `ClaudeRunner` itself with a stub agent command. The stamp tests go in `test_sdd.py`. The fake worker in `test_orchestrate.py` claims with a plain rename, so the `claims` tests write stamps into their fixtures.
- Whether a run is going, and what it has in flight, comes from its state on this machine: the helpers `held-tasks-of-ended-runs-adopted` (PR #56) adds for `held_outside` (states of every run, ended ones included, and whether one is going) rather than `unfinished_states`, which skips ended runs. ADR `2026-11-25-runs-share-a-repo-through-git` keeps runs from coordinating through local files or PIDs; this check is a report for whoever reads it and decides nothing. The task's lock and its claim still decide who takes a task on.
- After PR #56, `held_outside` already reports a task left by a finished run on this machine. This task adds the run's name from the lock or the claim for the case where no run state here has the task.
- The open PR comes from `host pr-find`, and the open questions that block the task from `sdd --main questions`, as the driver's adoption of answered holds reads them.
- Recovering an orphan is out of scope: `sdd orchestrate add`, `rework` and `sdd release` already do it. The `orphaned` line may suggest them.
