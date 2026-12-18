# sdd: the task workflow


An opt-in, per-project workflow for features too big for one PR. Agents record what the product wants as business rules and the design as architecture decision records (ADRs), and split the work into tasks with dependencies, all kept as files, so the reasoning behind the code answers later questions and several people or agents can work on tasks in parallel without duplicating effort.

It needs `python3` (3.9+) and, for shared mode, a repo on GitHub and `gh` logged in to it (the only host supported so far, `docs/hosting.md`); `graphviz` (`dot`) is optional, for rendering the dependency graph.

You drive it by asking your agent; the installed skills and the `sdd` CLI do the rest. A typical sequence:

```text
# 1. Once per repo: pick the mode, optionally write the goal and principles
/sdd-setup-task-workflow

# 2. Per feature: design it into a spec, ADRs, rules and tasks (in shared mode, merge its PR)
/sdd-planning add rate limiting to the API

# 3. In a new session: run the tasks, optionally only the path to a target task
/sdd-orchestrate 3 merge=low for=add-rate-limit-middleware

# 4. Answer the open questions: in another session while the run goes on (held PRs pick
#    the answers up), or in the orchestrator's session once it reports
/sdd-answer-questions

# 5. Now and then, when `sdd validate` warns about it: restate ADRs that collected amendments,
#    retire review checks tests enforce, close stale questions
/sdd-maintenance
```

Step by step:

1. **Set up** a repo once: "set up the task workflow". Pick a mode:
   - **Shared**, for repos you own or collaborate on: the data lives in the repo (or a separate one), and `AGENTS.md` gets a section telling agents about it.
   - **Local**, for repos you don't own: the data lives only on your machine and nothing about the workflow reaches the repo, its commits or its PRs. Agents don't see it until you ask for one of the steps below.

   The agent then offers to write two short project docs, `goal.md` (the problem, the users, what success looks like, non-goals) and `principles.md` (what every change must respect), through a section-by-section interview that keeps them in scope and within a length limit. Both are optional and can be written or revised later ("write the project goal", "the goal changed"); planning and reviews read them so no feature is designed in isolation.
2. **Plan** a feature: `/sdd-planning` or "plan feature X". Called without a feature, it asks whether to plan something new or pick up a recorded idea that is ready. The agent first restates the feature and builds a reading list of what it builds on (`sdd context`: the foundation ADRs, the ADRs and specs in the feature's areas or cited by the code it touches, the tasks that used them, and the questions and ideas on them), confirming it with you. It then proposes the feature's shape, the rules it introduces or must keep, the decisions and the tasks, sized to the feature, and once you agree writes them: a feature spec that every task links and workers settle open details from, ADRs, business rules, and tasks. Business rules say what the product wants, generally enough that later work follows them without asking ("external calendars stay in sync with ours" answers "is the event removed when the booking is cancelled?"): the same kind of record as ADRs, listed to every planning session whatever its area, and cited from the code that enforces them (`rule: <name>`). An ADR is written only for a decision that is hard to reverse or picks between real alternatives, and starts with what it is for. An accepted record states the decision as it stands: one that no longer fits is restated in place with your agreement or superseded, never patched with exceptions. Specs describe what a component is and why, above the code, and are updated by the PRs that change them; a task that only uses a component links its spec with `uses:` and reads its summary alone, and `sdd cost` shows which docs cost the most to read across tasks. Either can end with a short `## Review checks` list, the project-specific things a reviewer verifies on changes in its areas; `sdd checks` collects them per area or task, so a bugfix in one area gets a few checks and a feature across three gets the union, with nothing global beyond `principles.md`. In shared mode this goes to main through a PR before any task starts.
3. **Work** on a task: "work on task X" (or "what tasks are ready?"). The agent claims it, branches and implements, and stops before committing. In shared mode the claim is a PR, so each task has exactly one owner; merge it to let the agent continue.
4. **Finish**: "create a PR for task X" commits the work and opens the PR. When the task data lives in the code repo, merging that PR also marks the task done; with a separate data repo or in local mode, `sdd done X` runs after the merge instead.
5. **Review**: "review the PR for task X". The agent checks the PR against its task and ADRs: scope, unplanned breaking changes, task/ADR references, the task's state after merging, whether the tests actually test the feature, and redundant tests. It reports findings and the PR's risk level without changing anything.
6. **Orchestrate** (optional): ready tasks run end to end with headless agents: each worker claims and implements a task, a reviewer agent reviews the PR, a fresh worker applies the feedback, and the PR is approved (when the host allows it) and merged if its risk is within the merge policy, the way the repo lands PRs (its required checks, merge method and queue are its own). Claim PRs are always merged. The loop is `sdd orchestrate`, a script rather than a model: it decides every step from the task files and the review markers on the PR (`sdd round`), so its cost doesn't grow with the run, and models run only for the work and for the two steps that need judgement (a finding the worker and the reviewer still disagree on, a failure it can't classify). Each agent reads a short role file and only the docs that role needs, and gets its task's context from one `sdd brief` call. A PR whose review turns up a decision only you can make is held with a blocking question on main, you get a ping, and it resumes once you answer. The run works through the tasks that were on main when it started (tasks marked `needs: user` or similar are left to you); with targets (`for=<slug>`, several in priority order) it works only what they need, longest chain first, following the plan as planning sessions change it and pausing a target whose plan grew a lot. Tasks whose prerequisites are done run in parallel up to the concurrency: which tasks would step on each other is the plan's to say, as dependencies. `sdd orchestrate ui` serves a page with the queue, what is in flight, held PRs, the questions raised and a graph of the run's tasks and what each waits on; `status`, `stop`, `pause` and `targets` change or read the run from any shell. Several runs can share a repo, on one machine or several: their claims are the only lock between them. Tasks planned as very simple (`sdd new --light`) get their worker on a cheaper model, and `sdd escalations` shows how often one still needed the default model. Invoke it as `/sdd-orchestrate [concurrency] [merge=none|low|medium|high|all] [approve=yes|no] [model=<model>] [for=<slug>...] [slug...]` (defaults: 1 worker, `merge=none`, `approve=yes`, the models the repo records with `sdd init --model-*`, no target), or the same in words; the skill confirms the `sdd orchestrate start --detach` command it becomes and launches it, and the run goes on in the background after the session ends. Meanwhile the session waits on `sdd orchestrate wait`, which wakes it only when the run needs you (a held PR, a dropped task, a crashed driver) or ends, and tells you what happened:

   ```text
   /sdd-orchestrate                                  # 1 worker, leave every PR for you to merge
   /sdd-orchestrate 3 merge=low                      # 3 workers, merge low-risk PRs
   /sdd-orchestrate 2 merge=all add-rate-limit-store add-rate-limit-middleware
   /sdd-orchestrate 2 for=add-rate-limit-middleware  # only what the target needs
   orchestrate the tasks with 3 workers, merging up to medium risk
   ```

Follow-ups and shortcuts found along the way become tech-debt tasks. Ideas worth designing later, rather than now, become idea files (`sdd idea`, or ask any session to "record an idea"): never startable, they can wait on tasks (`--after`), `sdd ideas` lists them ready to plan first, and planning sessions find them by area and close them into the tasks and ADRs they became. Open questions become files too (`sdd ask`): each links the tasks and ADRs it concerns and must carry enough context to be answered without the conversation that raised it, and a question that blocks a task keeps it out of `sdd ready` until you answer it. `/sdd-answer-questions` walks you through them one at a time, most blocking first: a few lines on where each came up and why it matters, more on request, then your answer is recorded and turned into tasks or record changes where it calls for them (`sdd questions` lists them, `sdd blockers` only those that are the only thing holding up a task, with the work waiting behind it, `sdd answer <slug>` closes one). `sdd --help` lists the commands for checking state yourself (`sdd ready`, `sdd list`, `sdd show <slug>`, `sdd brief <slug>` for a task with everything linked to it, `sdd --main ...` to read main instead of your checkout). The agent-facing details are in `docs/`; the reasons behind them are in the repo's task data (below), for whoever changes the workflow next.

## Parts

- `skills/sdd-*` — the skills above. They hold only triggers and skill-specific instructions and point to `docs/` (rendered as `docs/sdd/`) for the shared ones.
- `docs/` — the agent-facing workflow docs. They reference core's docs (`../planning.md`, `../pull-requests.md`, ...), which are always installed. In an orchestrated run, `dispatch.md` is the contract between the driver and its agents and `role-*.md` what each agent reads first.
- `bin/sdd` — the CLI the skills and docs drive: an entrypoint for the `sdd` package in `lib/sdd/` (`ops/` what the commands do, `cli.py` their command line, `project.py` the task data, `ports.py` all git and `gh` calls and a run's own state).
- `bin/sdd-orchestrate` — the driver of orchestrated runs (`sdd orchestrate`), with its progress page: an entrypoint for `lib/sdd/orchestrate.py` (the driver, which calls `sdd.ops` in process) and `orchestrate_cli.py` (its command line).
- `plugins/claude-code/sdd-decisions` — a Claude Code band with the open questions and the decision holding up the most work ([README](plugins/claude-code/sdd-decisions/README.md)).
- `tests/` — pytest suites for `sdd` (run in process through `sdd.cli.invoke`, with a few tests of the executable) and the orchestrator (in process too, but for a few tests of `bin/sdd-orchestrate`), against throwaway git repos and bare remotes.

Why the workflow is the way it is lives in this repo's own task data, at `docs/` in the repo root: the ADRs on how it is built, the business rules it follows, and a spec per part (`sdd-records`, `sdd-planning`, `sdd-review`, `sdd-orchestrate`) with the cases that shaped it. They are for developing the workflow, not for its users: nothing installed (`docs/`, `skills/`, `bin/` and its comments) cites or links them, and an installed doc states what it needs from one in its own words.
