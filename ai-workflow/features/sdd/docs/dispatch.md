# Task Workflow: Dispatching Sub-agents

How the orchestrator starts or messages a worker or reviewer (reasons: `orchestrating.md`). Re-read this file after every compaction, which keeps what happened and drops rules like these; `sdd round` prints its path as a reminder.

- **A task's first worker**: a new agent with `role-worker.md`, on the cheaper model when `sdd ready`'s `worker` column says `light`, the default otherwise.
- **On an open PR**, run `sdd round <slug>` before every dispatch and do what it prints, not what you remember:
  - `next`: `review` gets `role-review.md` in round 1, `role-rereview.md` after; `fix` and `final-fix` get `role-fix.md`; `approve` is `orchestrating.md`, steps 4 and 5; `stop` hands the PR to the user as it is.
  - `agent`: `fresh` is a new agent; `resume` a message to the worker that made the last commit, or a new agent where the tool can't resume one that has reported.
  - `model`: `default` is the run's, `stronger` a more capable one; without the line, a resumed worker keeps its own.
- **One agent per worktree**: start the next only once the last one has reported.
- **The prompt** is one or two lines: the role file's path (next to this file, `{{AI_WORKFLOW_DOCS_DIR}}/sdd/`), the slug, the worktree (workers), the PR, the last checks' commit (reviewers) and the other lines `sdd round` printed, e.g. `Follow <docs>/sdd/role-fix.md. Task add-rate-limit, worktree ../app-worktrees/add-rate-limit, PR 41, round: 2, reviews: 101 205, decisions: 150.` Add only what no file holds: your decision on a `disputed` finding, a `hold` to apply, a held question's answer, a failed check, a task changed on main. Nothing the role file says, and no wider report than it asks for.
- **Findings** stay on the PR: don't read, relay or summarise them. Read a comment only to decide a `disputed` finding.
- **Reports** are the role file's `key=value` lines. Act on `hold`, `other_task`, `disputed`, `held`, `split`, `planning`, `stopped`; keep `rejected`, `proposed` and `failed` for the run's report, and `pr`, `checks` and comment IDs until the next dispatch. Don't quote a report in your replies: what you write is re-read on every later turn.
