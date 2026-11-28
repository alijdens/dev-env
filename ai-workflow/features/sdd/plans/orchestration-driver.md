# Plan: a deterministic driver for orchestrated runs

## Goal

Run the orchestration loop of `orchestrating.md` without a model in the loop. Models run only for the work (worker, reviewer, fix worker) and for the few steps that need judgement (a `disputed` finding, a failure the script can't classify, a conversation with the user), and each gets only what that step needs.

Why: in the measured turnos runs the orchestrator itself, not counting its sub-agents, took 512 to 1066 turns with an average context of 285K to 372K tokens, 190M to 300M cached tokens re-read per run. About 70% of that was mechanical turns (fetch and reset, `sdd ready`, worktrees, dispatches, `gh pr ready`/`merge`, waits, pending items) re-reading a context made large by status narration and the user's design discussion.

Every choice below serves that goal. A step that brings a long-lived model context back into the loop, or that makes a model re-derive state a command can print, goes against it and has to be called out.

What carries over from today's workflow unchanged: the roles and their files (`role-*.md`), the one-line dispatch prompts (`dispatch.md`), the `key=value` handbacks, `sdd round` and the PR comment markers, holds through `sdd ship`, and the limits (round cap, retry once, stall timeout).

## Outer shape

### Commands

```text
sdd orchestrate start [--target <slug>...] [--concurrency N] [--merge none|low|medium|high|all] [--approve yes|no]
                [--budget <tasks>|<duration>] [--replan-limit N] [slug...]
sdd orchestrate status [--json]          # the derived state: queue, in-flight steps, holds, questions
sdd orchestrate stop [--now]             # pick nothing new / also stop running agents
sdd orchestrate pause <slug> | resume <slug>
sdd orchestrate targets <slug>...        # replace the target order mid-run
sdd orchestrate continue <target>        # resume a target paused on a significant re-plan
sdd orchestrate ui [--port N]            # serve the progress page
sdd orchestrate report                   # the end-of-run report, also written when the run ends
```

`start` runs in the foreground (the user puts it in tmux or a terminal tab) and is safe to kill and start again: it resumes from what git and GitHub say (below). Every other command talks to the run through its state directory, so any shell, or a Claude Code session, can drive it.

### Where the user talks to the run

The user's conversation moves out of the loop into an ordinary session (the `sdd-orchestrate` skill becomes "start the driver, then answer the user from `sdd orchestrate status`"). That session never holds the loop's history, so a design discussion costs only its own turns. What it changes reaches the driver through the repo, not a channel of its own:

- A scope change is a task edit shipped to main with `sdd ship --merge`; the driver's refresh already diffs in-flight tasks and specs and forwards the change to a fix worker.
- An answer to a held question is `sdd answer` shipped to main; the refresh sees the hold lifted and sends the answer to a fix worker.
- Stop, pause and target order go through `sdd orchestrate` commands.

### The progress page

`sdd orchestrate ui` serves one local page that renders `sdd orchestrate status --json`, polling it every few seconds. The page reads only; changing the run goes through the commands above.

- The queue in target order: each task with what it waits on (prerequisites, a question, a clash with an in-flight task).
- In flight: task, step (worker / review rN / fix rN / final fix / checks / merge), since when, model, PR link.
- Held PRs and blocking questions at the top; non-blocking questions raised since the run started in a list below.
- Done during the run: merged PRs with their risk, and tasks dropped or handed to the user, with the reason.

Pings: a desktop notification (`notify-send`) and, when an `SDD_NOTIFY_URL` is set (an ntfy topic, for the phone), a POST to it, sent only for what blocks: a PR held on a question, a target paused on a significant re-plan, nothing in flight able to move, or a run that stopped. Non-blocking questions only show on the page and in the report. The `sdd-decisions` band in Claude Code keeps reading `sdd blockers`, so held PRs show there too without new code.

## Deeper details

### State: derived first, a small run file for the rest

Most of the run's state is already durable, so the driver derives it on each refresh instead of storing it:

| State | Derived from |
|---|---|
| Task graph, states, what is startable | the task files at `origin/main` (`sdd ready`, `sdd ready --for`) |
| Run start snapshot | the main commit recorded at start; `sdd` reads data at any commit from git objects |
| Claimed | `tasks/in-progress/` on main |
| Next step on a PR | `sdd round <slug>` (review and decisions markers) |
| Risk of a PR | the review marker |
| Held PRs, blocking questions | `sdd blockers --json --main` (`held`) |
| Questions raised during the run | `sdd questions --since <start commit>` |
| Worktrees of the run | `git worktree list` under the run's worktree directory |

What only the run knows lives in `run.json` under `$(git rev-parse --git-common-dir)/sdd-orchestrate/`, one per repository, so every worktree and every shell sees the same run:

```json
{
  "started": {"at": "2026-11-24T10:00:00Z", "main": "63f31fdca"},
  "settings": {"targets": ["deploy-production"], "concurrency": 3, "merge": "medium", "approve": "no",
               "budget": null},
  "control": {"stopping": false, "paused": ["ops-backups"]},
  "agents": {
    "web-account-header": {"role": "fix", "round": 2, "model": "default", "pid": 41233,
                           "session": "c1f0…", "started": "…", "last_change": "…", "attempts": 1,
                           "log": "agents/web-account-header-fix-2.jsonl"}
  },
  "handbacks": {"web-account-header": ["rejected=f3: out of scope", "failed=screenshot: no browser"]}
}
```

Restart rule: on start, the driver reads `run.json`, drops agents whose process is gone (they count as a failed attempt, as a stall does today), and dispatches whatever `sdd round` says each open PR needs next. Nothing is recovered from a log.

`handbacks` keeps only the lines that have no other home (`rejected`, `failed`, `proposed`, `note`) for the report. An option worth taking later: workers post `failed` and `proposed` in the decisions comment too, so the run file shrinks to settings and live agents.

### The loop

```text
on start: record main, write settings, recover agents
loop:
    wait for: an agent exit | a check exit | a command | the refresh timer (2 min)
    refresh():
        fetch -q; old, new = last main, origin/main
        forward_scope_changes(diff old..new on in-flight tasks and specs)
        lift_holds(sdd blockers --main)          # an answered hold sends its answer to a fix worker
        drop_runs_moved_by_others()              # task left in-progress outside the run
    for each agent that exited: handle_handback(agent)
    for each agent stalled (no worktree change and no output for 30 min): stop it, count a failed attempt
    advance each open PR with no agent: act on `sdd round` (review | fix | final-fix | approve | stop)
    while a slot is free and not stopping: start pick()
    write status.json for `status` and the UI
    if nothing in flight and nothing startable: write the report and exit
```

```mermaid
sequenceDiagram
    participant D as sdd orchestrate
    participant G as git and GitHub
    participant W as worker / reviewer (claude -p)
    participant J as judgement agent (claude -p)
    participant U as user session and UI
    D->>G: fetch, sdd ready --for, sdd round, sdd blockers
    D->>W: one-line dispatch prompt (role file, slug, worktree, PR)
    W->>G: claim, commits, PR, review or decisions comment
    W-->>D: exit + key=value handback
    D->>G: gh pr ready / merge per policy, sdd ship for holds
    D-->>J: only for disputed or unclassified failures
    J-->>D: one decision line
    D-->>U: status.json, pings for blocking items
    U->>G: scope changes and answers, shipped to main
    U->>D: stop, pause, targets
```

### Picking with targets and clashes

`pick()` goes through the targets in order and takes the first task from `sdd ready --for <target>` (without targets, `sdd ready`) that passes every gate:

1. Not in flight, not paused, no `needs` unless named in the inputs, within the budget.
2. **No clash with an in-flight task.** Two tasks clash when either changes a spec the other links with `spec:`; `uses:` only reads a spec and doesn't count. Shared sequences (migration numbers, enum values two PRs allocate from) aren't gated: telling them from a review check's wording is judgement, so a collision surfaces in the later PR's checks once main comes in.

The machine's load (several workers running heavy test suites at once) isn't gated: concurrency is the only bound for now. Classes derived from the linked records' areas don't separate turnos's tasks (most link both `backend` and `web` records, or none), and a lock that each project names around its heavy commands is configuration nobody should have to write.

**Targets follow the graph.** Each refresh recomputes `sdd ready --for <target>` from main, so a prerequisite that planning adds to a target joins the run; otherwise the target could no longer start and the run would end short of it. A run without targets keeps today's rule: the tasks on main at the start, plus what its own merges and splits make ready. Each change to a target's set since the start commit is a notice on the page (tasks added, tasks removed), and the run carries on, unless the change is significant:

- the target's set grew by more than `--replan-limit` tasks since the start (default 3), or
- the target itself was removed, renamed or moved out of `todo`/`tech-debt` by someone else.

Then the driver stops picking for that target, pings, and waits for `sdd orchestrate continue <target>` (or a new target order); the other targets keep going. An in-flight task that gains an unfinished prerequisite is re-planning, as today: it's dropped from the run and reported.

A skipped task shows on the page with the gate that held it ("clashes with web-account-header on spec single-assistant-conversation").

While tasks run, the refresh also checks each pair of pushed in-flight branches for real conflicts with `git merge-tree --write-tree <a> <b>`, which needs no checkout; touching the same file without a conflict isn't one. A conflict the plan didn't predict is a notice on the page and decides merge order: the PR whose task the other waits on, or else the first opened, merges first, and the other gets main merged in by its next fix worker. Neither task is paused: stopping a worker mid-task loses its context, and a clash that only shows at runtime surfaces in the second PR's checks after main comes in, as today.

### Running agents

An agent is one headless process per role and round, run in its worktree:

```text
claude -p "<dispatch line>" --model <model> --output-format stream-json \
       > <state dir>/agents/<slug>-<role>-<round>.jsonl
```

- Permissions stay as today's sub-agents have them: no `--permission-mode` flag, so each agent runs under the user's configured default mode, as a sub-agent inherits the orchestrator's, and the role files keep the rules on what each role may do. An action the mode would ask about has no one to answer it headless; the role files' "stop and report when stuck" turns it into `stopped=` or `failed=`.
- The prompt is the line `dispatch.md` defines, built from `sdd round`'s output; nothing else goes in it except what no file holds (a decision on a `disputed` finding, a hold, an answer, a failed check log's path).
- The handback is the `key=value` lines of the final message, parsed by the role file's keys. A final message without the role's first key is "no usable report": retry once, then drop the task, as today.
- `resume` (the final all-low fix) is `claude -p --resume <session>`, using the session ID from the agent's first output event.
- `model: light|default|stronger` maps to model IDs in the driver's settings, defaulting to the current family.
- The runner is a command template, so other tools that install these docs (codex, agy) can plug in later. Only Claude is in scope for the first version.

Handback actions:

| Key | Action |
|---|---|
| `pr`, `checks` | the PR exists; `sdd round` takes it from here |
| `stopped` | retry once, then drop and report |
| `held` | `sdd ship` the question to main (if the worker didn't), free the slot, ping |
| `split` | the new task joins the run's set |
| `planning` | merge that planning PR (`gh pr merge`) |
| `hold`, `other_task` (reviewer) | forwarded to the next fix worker, or to `other_task`'s worker, by ID |
| `disputed` | judgement agent (below) |
| `rejected`, `proposed`, `failed`, `note` | kept for the report |

### Approve and merge

Once `sdd round` says `approve`: `gh pr ready`, then `gh pr review --approve` unless `--approve no` (best effort, as today). If the review marker's risk is within the merge policy:

1. Bring main in only now, and only for one PR at a time: a merge queue of length one, so main doesn't move under a PR whose checks are running.
2. `sdd changes` on main's range decides what to run: nothing new for `docs`, `sdd validate` plus the open-tasks test for `tasks`, the project's pre-merge command for `code`.
3. The pre-merge command is the project's, from the driver's settings: `--pre-merge "make check-docker"` for turnos while it has no CI, or `gh pr checks --watch` where Actions runs. Its log goes to the state directory, and a failure goes to a fix worker as a finding with the log's path.
4. `gh pr merge --squash --match-head-commit <head>`, then remove the worktree, and `sdd done` where the data lives outside the code repo.

A merge conflict while bringing main in goes to a fix worker, as today; past two such rounds the PR goes to the user.

### Judgement agents

Short-lived `claude -p` calls on the default model, each with a prompt that names its inputs by ID instead of quoting them:

- **Disputed finding**: the review and decisions comment IDs and the task's brief command. It returns `decision=<finding>: fix|drop: <reason>`, which goes to the next fix worker and the reviewer, as the orchestrator's decision does today.
- **Triage**: a step the driver can't classify (a command exiting with an error the driver doesn't expect, a PR in a state `sdd round` rejects). The prompt names the step, the command and its stderr's path. It returns one of `retry`, `drop=<reason>`, `user=<question>`, so the driver never improvises and the model never runs the loop.

### Report

`sdd orchestrate report` assembles what `orchestrating.md`'s "Report" lists from the derived state and `handbacks`: one row per task (PR, risk, final state, rejected findings, failed steps), proposed records awaiting acceptance, tasks skipped for `needs`, tasks added to main during the run, target reached or what holds it, `sdd escalations`' summary line, then `sdd blockers` and `sdd questions --since <start>`. It's written as Markdown in the state directory and printed when the run ends.

### Code layout and tests

- `bin/sdd-orchestrate`, a separate executable that calls `sdd` subcommands and reads their output, so the 3300-line `sdd` keeps the data model and the driver only orchestrates. `sdd orchestrate …` forwards to it. The commands it reads gain `--json` where they lack it (`ready`, `round`, `questions`, `list`).
- Tests drive it against throwaway repos and bare remotes like `test_sdd.py`, with the existing fake `gh` and a fake agent binary that writes canned commits, comments and handbacks. The loop runs on an injected clock and event queue, so stall timeouts and refreshes are tested without real waiting.

### Delivery, in PR-sized steps

1. `--json` for `ready`, `round`, `questions` and `list`.
2. `sdd orchestrate status` alone: the derived state from git and GitHub plus an empty run file. Useful on its own next to today's orchestrator.
3. The loop at concurrency 1 with merge `none`: pick, worktree, worker, review and fix rounds via `sdd round`, stall and retry, restart.
4. Approve and merge: policy, merge queue, `sdd changes`, pre-merge command, worktree cleanup.
5. Holds, scope changes, `split`, `planning`, judgement agents.
6. Targets, clash gates, conflict check between branches.
7. The progress page and pings.
8. The `sdd-orchestrate` skill and `orchestrating.md` rewritten around the driver; `dispatch.md` stays the prompt contract.

Measure after step 5 on a real turnos run: orchestrator-side tokens (judgement agents only) against the runs above.
