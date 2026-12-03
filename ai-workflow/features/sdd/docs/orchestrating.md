# Task Workflow: Orchestrating Tasks

An orchestrated run takes ready tasks through claim, implementation, review and fixes, and merges the PRs its merge policy allows. `sdd orchestrate` (the driver) runs the loop: every step is a rule over what git and the hosting service hold (task files, PR comment markers, `sdd round`), so no model holds the run's history. Models run only as headless agents, one per step: a worker, a reviewer or a fix worker reading its role file (`dispatch.md` is the prompt each one gets), and two short-lived ones for what needs judgement: deciding a `disputed` finding, and triage of a step that failed in a way the driver can't classify. The `sdd-orchestrate` skill launches it and relays what `sdd orchestrate wait` reports; any session answers the user about the run from its status, and none runs the loop itself.

## Inputs

- **Concurrency** (`--concurrency`, default 1): how many tasks are in flight at once, each with at most one agent running.
- **Merge policy** (`--merge`, default `none`): which implementation PRs merge, by the risk the last review rated: `none` merges nothing; `low`, `medium`, `high` merge PRs rated up to that level; `all` merges anything, critical included.
- **Approve** (`--approve`, default `yes`): `no` marks PRs ready for review without approving them.
- **Review areas** (`--review-area <area>...|none`): the areas whose PRs the user reviews themselves: the run approves them and never merges one, whatever its risk ("Merge" below). The flag replaces the repo's `sdd-review-areas:` line for the run (`sdd init --review-area <area>...`, read from the checkout the run starts in) and `none` clears it; without either, merges go by risk only. Task slugs go before the flag, which would read them as areas.
- **Tasks** (positional slugs): limit the run to these, started once ready; their `needs` don't skip them. Otherwise the run's set is every task on main when it starts, plus the rest of a task a worker split. Tasks others add to main during the run don't join it by themselves: a planning session running in parallel would otherwise keep the run going indefinitely. Its status and report list them with the `sdd orchestrate add` that takes them in ("While it runs").
- **Targets** (`--target <slug>...`, in priority order): each target with every unfinished task it waits on. Unlike a run without targets, the set follows the graph: a prerequisite planning adds to a target joins the run, since the target can't start without it. Any change to a target's set is a notice; one that grows it by more than `--replan-limit` tasks (default 3) pauses that target until `sdd orchestrate continue <target>`, and a target removed or renamed on main pauses until `targets` drops it. A target in progress outside the run isn't paused: the run waits for it to be done, and the notice says who has it; when that is another run on this machine whose driver isn't running, the notice pings and gives the command that resumes it. A new run lists those stranded runs when it starts. A target is reached once it's done.
- **Budget** (`--budget`): a number of tasks or a duration (`90m`, `3h`); once reached, no new task starts and in-flight ones finish.
- **Models** (`--model-default`, `--model-light`, `--model-stronger`): the model for each slot below ("Models"), over what the repo's `sdd-models:` line sets for it (`sdd init --model-<slot>`, read from the checkout the run starts in), over the built-in defaults: the agent tool's own model, `sonnet` and `fable`.
- **Run name** (`--run`): a new run is named after its first target or task (`all` without either, with `-2`, `-3`... when taken). The name is how the commands reach it.

What has to pass before a PR lands, the merge method and a merge queue aren't inputs: they are the repo's (`hosting.md`), and the driver only asks the host to merge.

## Starting a run

`sdd root` must succeed. Confirm the inputs with the user in one line, as the start command they become, then run `sdd orchestrate start --detach ...`: it sets the run up, so a bad input fails right away, then leaves the driver running in the background, where it outlives the session that launched it (its output goes to `driver.log` in the run's state), and prints the run's name and its progress page's URL (`--ui-port`, default 8765, or the next free port; `sdd orchestrate ui` serves it on its own). Without `--detach` it runs in the foreground until the run ends, for a terminal the user keeps open. `start --run <name>` resumes an unfinished run from what git and the host say; its settings stand.

The driver keeps the user's checkout untouched: it works in a worktree of its own at `origin/main` (`../<repo>-worktrees/orchestrator-<run>`, refreshed before every pick, removed when the run ends) and one per task next to it, and keeps its state in the git common dir (`sdd-orchestrate/<run>/`: `run.json`, `status.json`, the agents' logs, `report.md`).

## While it runs

- **Where it stands** comes from the progress page or `sdd orchestrate status` (or `--json`), read when the user asks, not polled: the driver pings the user itself for what blocks (a held PR, a task dropped or left to them, a paused target, the remote out of reach, the run ending). `sdd orchestrate wait` blocks until one of those happens, or the driver stops without ending the run, prints it with the command to run next and exits (3 needs the user, 4 the driver is gone, 0 the run ended), for a session that watches the run.
- **Changing the run**: `sdd orchestrate stop` picks nothing new and lets running agents finish their step, then ends the run; `stop --now` also stops the agents, leaving their branches pushed. `pause <slug>` / `resume <slug>` hold a task's next step, `targets <slug>...` replaces the targets, `continue <target>` takes a paused target on from its plan as it now stands.
- **Adding tasks**: `sdd orchestrate add <slug>...` adds tasks to a run going, e.g. one the user just planned, as its start command would have: in a run with targets they become targets after its own, each with what it waits on and a re-plan limit counted from the add; otherwise they join its tasks, and their `needs` don't skip them. A slug that isn't a task on main fails the command; a run that is finished or stopping refuses it. At its next pass the driver refreshes from main, applies a pending `targets` first, and posts one notice of what it added and why it left any out: a task done, in the run already, or in progress outside it (another run's, or a PR held or left to the user) isn't added, while a todo task another run also covers is, and the claim decides which run takes it. Added tasks count against the budget, and once it is spent they don't start. From then on they are the run's own: their holds, answers and `rework` go to it. Only the user's command adds tasks: a session runs `add` when the user asks for it, never to keep a run going.
- **Sending a PR back**: `sdd orchestrate rework <slug> -m "<finding>"...` (or `--file <findings>`) posts the user's review as the PR's next round, for a PR no run is working on (one left to the user, or whose run ended). It counts as `medium` findings, so a fresh fix worker applies it and a re-review follows; the fix worker can't reject them, only hold the PR on a question, and the round cap doesn't stop them. The request is `refs/sdd/rework/<slug>/<round>`: the first run going, or started, over that task (named, or one its targets wait on) to refresh takes the PR on through the task's lock (below) and deletes it, under its own merge policy. Until one does, the request waits; `rework` says which run will take it, or gives the start command when none covers the task.
- Every command takes `--run <name>`; without it, it acts on the only run going, and with several going it lists them and asks for one. `status` without `--run` shows every run going.
- **A scope change** the user asks for goes to main (below); the driver sees it on its next refresh and sends it to the task's next fix worker.
- **An answer** to a held question is the user's (`sdd-answer-questions`), shipped to main; the driver takes the PR on from there.

When the user changes the inputs mid-run, restate the new reading in one line and wait for the answer before acting on it: a misread merge policy is cheap to confirm and expensive to undo.

## The loop

The driver repeats, on every agent's end and every couple of minutes: refresh from main, read the agents that ended, move each task one step, fill free slots.

1. **Pick** the first task of `sdd ready` (with targets, of `sdd ready --for` each target in order) that isn't in the run and has no `needs` unless the user named it (at start, or with `add`). Sharing a spec doesn't hold a task back: which tasks would step on each other is the plan's to say, with `after:` (`planning.md`, "Dependencies"). A task whose claim was pushed since the last refresh (its claim branch, or its move to `in-progress` on main) is skipped.
2. **Work**: a worktree at `origin/main` and a worker (`role-worker.md`), on the light model when the task is marked `worker: light`.
3. **Review and fix**: from the worker's report on, `sdd round <slug>` says what comes next, and the driver does it:
   - A fresh reviewer each round isn't anchored on the worker's reasoning or its own earlier rounds.
   - A fix goes to a new worker, not the one that built the PR: a resumed worker re-reads its whole session on every turn.
   - A round with only `low` findings goes as one last fix of all of them to the worker that made the last commit, resumed. It lands without a re-review when it is small: every low fixed, no file added and at most 20 lines changed, generated files (`linguist-generated` in `.gitattributes`, as the reviewed commit has it) and what a merge of main brought in left out. Lows aren't worth a round of their own, but neither a bigger change nor a rejection lands unjudged, so anything else, or what can't be measured, goes to a re-review. It is the only fix that lands unreviewed, and the report names its review comment and commits.
   - Findings stay on the PR: the fix worker reads them there and rejects what it can with a reason, and the re-review judges the reasons. A `disputed` finding (rejected again after the re-review re-raised it) goes to a judgement agent, whose decision goes to the next fix worker when the finding stands and to the reviewer either way.
   - Whatever reaches a task after its PR is open and isn't a review (a scope change, a held question's answer, a failed check, a conflict with main, another review's `other_task`) goes to a new fix worker, and its fix to a review. When a review is waiting for its fix, it goes with that fix instead, so neither is left aside. A `hold` or a judge's `fix` decision still waiting for a fix keeps the PR from being approved: it goes to a fix first.
4. **Approve** once `sdd round` says `approve`: mark the PR ready and, unless `--approve no`, approve it (best effort: hosts refuse self-approval unless the account may).
5. **Merge**, when the policy allows the review's risk and the PR is in none of the run's review areas: ask the host to merge the reviewed head (`sdd host pr-merge`), then follow the PR's state (`hosting.md`, "PR states") on every pass. A conflict with main, a branch behind it that the repo won't land, or a required check that failed withdraws the merge and goes to a fix worker, and its fix to a review. With the data in a separate repo or in local mode, `sdd done <slug> --merge` follows the merge. The worktree is removed once the PR merges or goes to the user.
   - A PR is in a review area when one of its areas is that area or under it (`web/ui` covers `web/ui/forms`, not `web` or `web/uikit`). Its areas are its task's (`areas:`) and the ones its reviews say the diff touches (`areas` of `sdd round`). Such a PR is approved and left to the user, with the area in the reason.
   - With review areas set and a last review that names no areas (its marker has no `areas=`), the PR is left to the user too: the run can't tell it is outside them, and an unattended merge there is what review areas prevent.

The driver also checks every pair of pushed in-flight branches of the run for conflicts (`git merge-tree`): a conflict the plan didn't predict is a notice. Neither task is paused; the conflict surfaces in the later PR's merge once the earlier one lands.

### Models

- Reviewers run on the default model: the review is what lets a PR merge unattended, so it is not where to save.
- A task planned as very simple (`worker: light`) gets its worker on the light model. When its review has a finding above `low`, the fixes go to the default model and the first runs `sdd escalate`, so `sdd escalations` can say whether the mark pays off.
- From round 4 on, worker and reviewer run on the stronger model: a PR still open after three rounds is harder than the model it had.

Each agent runs under the user's configured permission mode, as a sub-agent would, and its role file says what it may do.

## What the orchestrator doesn't decide

The run applies the plan; it doesn't change it. Three things are the user's, whatever the merge policy says:

- **A finding that changes an accepted decision**, breaks a principle, or shows a criterion the code can't meet. The reviewer flags it `hold`, and the next fix worker holds the PR on it. It isn't resolved by picking a side, by "keep the behaviour and add a proposed ADR", by adding an exception to the record, or by rewording the criterion.
- **A decision a worker added.** An implementation PR that adds a `proposed` ADR or business rule may merge under the policy, but the report lists it under "decisions awaiting acceptance". One that supersedes an accepted record, or changes what one says, is a hold.
- **Facts not in the plan.** Agents get the task, its records and the PR; nothing the run can't source from them is sent as context. What a worker needs beyond that is a question.

### Held PRs

1. The worker or fix worker holds the PR on a question that blocks the task (`role-fix.md`, "A hold"). The driver holds it only when its `held=` names an open question, on the PR branch or on main, that blocks the task, since only that question's answer resumes it. Anything else (a note, an unknown slug, a question that blocks only other tasks) doesn't hold the PR: it goes on, and its report row says what the agent reported. A question that blocks only other tasks reaches main with the PR and holds those tasks there.
2. The driver ships the question file to main (`sdd ship --title "Hold <slug>: <question>" --merge`), so `sdd blockers` and the decisions band show it while the PR waits. The task stays `in-progress`, its slot is freed, and the user gets a ping.
3. Once the question is answered on main (checked on every refresh, and at the start of a later run over that task, named or one its targets wait on), a fix worker gets the answer and the loop goes on at step 3. A run over every task doesn't take on another run's held PR: its merge policy was set for the tasks it started.

Taking a PR on goes through the task's lock, since the run that held it, a later one and a rework request may all reach it: `refs/sdd/owner/<slug>`, pushed without force, so only the first push lands, whatever each run takes the PR on for. A run holds it from the PR's opening while it works on the PR, and frees it when the PR is held or the task leaves the run, trying again at each refresh while the remote refuses the delete; the run that loses reports the task as taken. A lock found on a PR the run just opened is most likely left by a run that's gone: the run waits on the task and pings the user with the command that frees it.

## Scope changes during a run

When the user changes what an in-flight task must deliver, the change goes to main before the worker hears of it, so a planning session elsewhere sees the same task the worker is building. Edit the task file (acceptance criteria, Notes) in a worktree of your own at `origin/main` and ship it with `sdd ship --title "..." --merge`; the driver forwards it to the task's next fix worker. Never put the change only in a prompt, and the worker must not write it into the task file inside its implementation PR: that PR carries the task's move to done, not its definition. A change big enough to split the task or add dependencies is re-planning: an in-flight task that gains an unfinished prerequisite is dropped from the run and reported, as is one whose worker stops because it needs re-planning. A dropped task keeps its claim. Once main has it released (`sdd release`) or with changed prerequisites, the run takes it again when it is ready, if the run is still going; a dropped task nobody changed on main stays out of the run. A retake doesn't count against the budget. What the dropped attempt left behind that a fresh worker can't start next to (a worktree kept for its uncommitted changes, a branch with commits only here or still on the remote) is the user's to save or remove: the task waits with a ping saying what, and is taken once it's gone. The same holds for a new run that finds such leftovers.

A planning PR a worker reports (`planning=`: another task's criteria it had to change, `working.md`, step 5) is merged by the driver.

## Limits

Agents can stall or loop, so each runs under a bound, and reaching one is a reportable outcome, not a reason to try harder:

- One PR, one review or one fix round per agent, and a report when stuck on a step (the role files).
- An agent whose worktree and output haven't changed for 30 minutes is taken as stalled, typically on a command waiting for input, and stopped; it counts as a failed attempt.
- An agent that ends without a usable report (without the first key of its role file's report) or was stopped as stalled is tried once more; on a second failure the task is dropped and reported.
- A review probes in the task's worktree, where the dependencies and build caches already are, so the driver, not the reviewer, is what guarantees the worktree is as the worker left it afterwards: a reviewer stopped mid-probe can't restore its mutant, and the next fix worker would commit it.
- At most 5 rounds with findings above `low` still open per PR, and past them a final fix that can't land unreviewed (`sdd round` then prints `stop`; lows alone always get their final fix), and 2 merges the host turned back (a conflict, a branch behind main, a failed check); past that, the PR goes to the user as is.
- A step that fails unexpectedly gets one triage agent, which says retry, drop, or what the user must do; a second failure of the same step drops the task.
- A command that fails on the network (a fetch, a push, a call to the host) is tried again with backoff for a few minutes, by `sdd` and by the driver. Past that the remote counts as out of reach: the user is pinged (at most once an hour), and the run starts no agent and no merge (agents already running go on) until a later refresh fetches again. An agent that stopped on it (`unreachable=`, or a `stopped=` naming a network error) gets the same step, with the same prompt, once the remote is back, up to 5 times. None of it is a failure of the task's step, and none of it ends the run.

## Several runs

Runs can share a repo, on one machine or several. Each has its own state and orchestrator worktree, and they coordinate only through what is pushed: a task belongs to the run whose claim pushed first, an open PR to the run holding its lock, and a run takes on only PRs of its own tasks. A worker whose claim another run won reports `taken=`, and the task ends as taken, not as a failure. Concurrency and budget are per run.

## Report

When the run ends the driver writes `report.md` (`sdd orchestrate report` prints it, or the state so far while it runs): one row per task (PR, risk, final state, rejected findings and failed steps from the agents' reports, the unreviewed final fix), proposed records awaiting acceptance, tasks skipped for their `needs`, tasks new on main since the run started (in a run over every task) with the `add` that takes them in while it goes, whether each target was reached and what holds it up, the summary line of `sdd escalations`, then the questions holding up work (`sdd blockers`) and those raised during the run. The run's end pings the user.
