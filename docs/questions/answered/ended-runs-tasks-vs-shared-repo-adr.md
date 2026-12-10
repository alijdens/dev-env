---
title: May a run over every task take on PRs an ended run here left, and judge a lock stale from local run state, against ADR 2026-11-25-runs-share-a-repo-through-git?
tasks: [held-tasks-of-ended-runs-adopted]
arch: [2026-11-25-runs-share-a-repo-through-git]
rules: []
blocks: [held-tasks-of-ended-runs-adopted]
asked: 2026-12-09
answered: 2026-12-10
---

## Question

Task `held-tasks-of-ended-runs-adopted` (PR #56) does what its criteria ask: a run over every task takes on the PR of a task an ended run on this machine left in progress, and a lock held by a run of this machine that is finished, or whose driver and agent aren't running, is forced over. Both contradict accepted ADR `2026-11-25-runs-share-a-repo-through-git`. Which way?

1. **Amend the ADR** (a successor or amendment on main, `planning.md`, "Changing a record"): a task whose run is dead belongs to no run, so a run over every task covers it and applies its own merge policy to it; a lock whose holder is a run of this machine is judged stale from that run's local state (`run.json` finished, or no live driver or agent PID). The PR then cites the new record.
2. **Confirm the ADR's Intent covers it** and have its Decision and Consequences wording corrected to say so, with no new record.
3. **Narrow the task** to what the ADR allows: an ended run's held task is taken on only when the user names it, adds it (`sdd orchestrate add`) or targets it; a run over every task leaves it, and no lock is forced over from local state. The every-task criterion and the lock takeover come out of the PR.

## Context

The ADR (`docs/arch/2026-11-25-runs-share-a-repo-through-git.md`) says:

- Decision, line 23: "Runs coordinate only through what is pushed, never through a local file or a process ID, so runs on different machines behave the same as runs on one."
- Decision, line 26: "A run takes on only PRs of its own tasks: named, or one its targets wait on. Its merge policy is the user's for those tasks."
- Consequences, line 41: "A run over every task takes on no PR another run started: the user names the task or targets it."

What the PR does against that (`ai-workflow/features/sdd/bin/sdd-orchestrate`):

- `covers` (line 386) returns True, in a run over every task, for a task `left_by_ended_run` (line 2421) finds: a run state under this machine's git common dir whose run is finished or whose driver isn't running. That is a PR another run started, taken on under this run's policy.
- `lock_left` (line 591) decides whether `take_owner` may force a lock over (`--force-with-lease`) from the holder's local `run.json` and from whether its driver and agent PIDs are alive: coordination through a local file and process IDs. A run on another machine can't be judged this way, so runs on one machine and on several now behave differently.

Why it matters: the spec's own Why for "A run's scope is the user's" (`docs/specs/sdd-orchestrate.md`, line 24) records a `--merge all` run merging two PRs of a `--merge none` run (2026-11-27). Under option 1 or 2, a run started over every task with `--merge all` (as `all-6` was, 2026-12-08) would merge PRs an ended run started under a stricter policy, as `all-4`'s were.

The task's criteria (`docs/tasks/done/2026-12-09/held-tasks-of-ended-runs-adopted.md`, Acceptance criteria) ask for both behaviours, and the PR description's Key decisions note the tension ("the ADR keeps a run to PRs of its own tasks") without resolving it. The review of round 1 (finding 1) held the PR on it as a planning gap: the criteria needed the ADR changed first.

Meanwhile the PR keeps the behaviour the criteria ask for. If the answer is option 3, the every-task coverage of ended runs' tasks (`covers`, `left_by_ended_run`, the `held_outside` text) and the local lock takeover (`lock_left`, `check_locks`) come out, with their tests; `add` and the worktree reuse stay, since the user's own command makes the task the run's.

## Answer

Option 2. The ADR's Intent is that two live runs never work on one PR; a run that ended or whose driver and agent are dead holds nothing. So a run over every task may take on its tasks, and a lock may be forced over when this machine's local state shows its run is gone. The Decision and Consequences of `2026-11-25-runs-share-a-repo-through-git` are restated in place to say so, with no new record. PR #56 stays as it is.
