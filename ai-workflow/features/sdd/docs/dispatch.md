# Task Workflow: Dispatching Agents

The contract between `sdd orchestrate` and the agents it starts (reasons: `orchestrating.md`): what each prompt holds and what each report must say, so the role files and the driver agree. A session that dispatches agents by hand, without the driver, follows the same rules.

- **A task's first worker**: a new agent with `role-worker.md`, on the light model when `sdd ready`'s `worker` column says `light`, the default otherwise.
- **On an open PR**, `sdd round <slug>` decides every next step:
  - `next`: `review` gets `role-review.md` in round 1, `role-rereview.md` after; `fix` and `final-fix` get `role-fix.md`; `approve` is `orchestrating.md`, steps 4 and 5; `stop` hands the PR to the user as it is.
  - `agent`: `fresh` is a new agent; `resume` a message to the worker that made the last commit (a headless session resumed by its ID).
  - `model`: `default` is the run's, `stronger` a more capable one; without the line, a resumed worker keeps its own.
- **One agent per worktree**: the next starts only once the last one has reported. So a reviewer whose worktree holds exactly the PR's head (nothing uncommitted, nothing unpushed) gets the line `probes=in-place` and probes there, and when it ends, however it ends, the driver restores the tracked files it left changed before the next agent starts.
- **The prompt** is one or two lines: the role file's path (next to this file, `{{AI_WORKFLOW_DOCS_DIR}}/sdd/`), the slug, the worktree (workers), the PR, the last checks' commit (reviewers) and the other lines `sdd round` printed, e.g. `Follow <docs>/sdd/role-fix.md. Task add-rate-limit, worktree ../app-worktrees/add-rate-limit, PR 41, round: 2, reviews: 101 205.` Then only what no file holds, one per line: a decision on a `disputed` finding (`decision=<finding>: fix|drop: <reason> (on review comment <id>)`), a `hold=` to apply, a held question's answer, a failed check's log, a task changed on main, a conflict with main. Nothing the role file says, and no wider report than it asks for.
- **Findings** stay on the PR: nobody relays or summarises them. Only the judgement agent for a `disputed` finding reads the review and decisions comments, by ID.
- **Reports** are the role file's `key=value` lines, the agent's final message. The driver acts on `hold`, `other_task`, `disputed`, `held`, `split`, `planning`, `stopped`, `taken` and `unreachable`, keeps `rejected`, `proposed`, `failed` and `note` for the report, and `pr`, `checks` and the session's ID for the next step. A key whose value is empty or `none` counts as absent.
