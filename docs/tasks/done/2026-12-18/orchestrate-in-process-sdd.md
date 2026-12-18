---
title: Move sdd-orchestrate into lib/sdd and call sdd.ops in-process over one snapshot per refresh
areas: [sdd/orchestrate]
after: [sdd-mutating-ops-and-cleanup, blocked-run-waits-and-alerts, restarted-run-forgets-left-prs]
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin, 2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
spec: [sdd-library-and-dst]
uses: [sdd-orchestrate]
claimed: 2026-12-18T02:38:42-03:00 axel.lijdens@gmail.com b7cc95 run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Move `ai-workflow/features/sdd/bin/sdd-orchestrate` into `features/sdd/lib/sdd/orchestrate.py` (and `orchestrate_cli.py`) behind a thin `bin/sdd-orchestrate` entrypoint, replace all `sdd(...)` and `host(...)` subprocess forks with direct in-process calls to `sdd.ops` and injected `Vcs`/`Host`/`Store` ports, and share one `Project.snapshot()` per refresh tick.

## Acceptance criteria

- `ai-workflow/features/sdd/lib/sdd/orchestrate.py` holds `Driver`, `ClaudeRunner`, `Notifier`, `report`, `watch`, and run-state helpers; `lib/sdd/orchestrate_cli.py` holds CLI parsing and `cmd_*` subcommands; `bin/sdd-orchestrate` is a thin executable entrypoint prepending `../lib` (from `os.path.realpath(__file__)`) to `sys.path[0]`.
- `sdd.ports` defines the real multi-file + sibling-run `Store` protocol and `FileStore` implementation matching `sdd-orchestrate`'s persistence surface (`dir`/`name`, `locked()`, `read`/`write`, `read_text`/`write_text`, `mtime`, `control`, `update_control`, `agent_log_path`/`agent_log_size`, `sibling_runs`).
- `Driver.__init__` accepts injectable `vcs: Vcs` (default `GitVcs(repo)`), `host: Host` (default `GitHubHost` from repo config), and `store: Store`, alongside `runner`, `notifier`, `clock`, and `sleep`, and routes all remaining static/uninjected runtime calls through those ports (`self.runner.result(...)` instead of static `ClaudeRunner.result(...)`, `self.store.agent_log_size(...)` instead of `os.path.getsize(...)`, `self.sleep(POLL_SECONDS)` instead of `time.sleep(POLL_SECONDS)`).
- Every `git(...)` call in `orchestrate.py` and `orchestrate_cli.py` goes through `Vcs` (expanding `Vcs`/`GitVcs` with all remaining orchestrator git operations listed in the feature spec: `mktree`/`commit-tree`, `--force-with-lease`, ref deletes, `worktree list`/`prune`, `merge-tree` conflict paths, `for-each-ref`/`update-ref`, etc.), and zero `sdd` subprocesses are spawned anywhere in `Driver` or `orchestrate_cli`.
- `Driver` resolves and caches `data_rel()` lazily once `self.orch` exists (never eagerly in `__init__`), and takes one `Project.snapshot()` per refresh in `load_data()` so `list_tasks`, `questions`, `ready`, `blockers`, and `escalations` share a single load (while `blocks_task()` still reads the PR's `t["worktree"]` separately).
- Both `__file__`-relative paths broken by moving into `lib/sdd/` are fixed: `docs_dir()` resolves `../..` (finding `.rendered/docs/sdd` or `features/sdd/docs`), and `cmd_start --detach` resolves `../../bin/sdd-orchestrate` explicitly instead of `__file__`.
- `Driver.guard()` and `Driver.unreachable()` handle in-process `sdd.Error` and `sdd.Unreachable` cleanly alongside `Failure` (preserving triage log formatting and retry behavior), and `status.json` serializes structured `sdd.ops` outputs to plain JSON cleanly.
- A test in `test_orchestrate.py` monkeypatches `subprocess.run`/`subprocess.Popen` to fail on any `bin/sdd` invocation, runs a full worker → review → merge cycle, and passes with zero `sdd` subprocesses.
- `test_orchestrate.py` imports `sdd.orchestrate` / `sdd.orchestrate_cli` directly (removing `SourceFileLoader`), switches its own `World` `sdd()` setup helper to in-process `sdd.ops` / `sdd.cli.invoke()`, adds thin subprocess smoke tests for `bin/sdd-orchestrate --help` and `.rendered/bin/sdd-orchestrate` isolation under ambient `PYTHONPATH`, and passes all tests.

## Notes

- Prerequisites: `sdd-mutating-ops-and-cleanup` delivers complete pure `sdd.ops` (including in-process `ship` validation and `done`); `blocked-run-waits-and-alerts` (PR #90) and `restarted-run-forgets-left-prs` (PR #88) are in-progress bug fixes editing `bin/sdd-orchestrate` and must merge first.
- Accurate line pointers on `origin/main` (`bin/sdd-orchestrate` is 3,537 lines):
  - `sdd`/`sdd_json`/`host` wrappers: lines 113–123; `docs_dir()`: lines 130–132; `Store`: lines 173–211.
  - `data_rel()` (`sdd root`): line 424; `load_data`/`closure`: lines 773–777; `check_targets`: line 1134; `blocks_task`: line 1422; `candidates`: lines 2284–2287; `status`: lines 2349–2394; `report_never_started`: line 2484; `end` (`escalations`): line 2526.
  - CLI subcommands calling `sdd`/`host`: `cmd_start` (line 2922, `--detach` at line 2972), `cmd_add`/`refuse_outside_prereqs_of_add` (lines 3068–3093), `cmd_rework`/`target_closure` (lines 3120, 3332), `cmd_claims` (lines 3151–3153). (`cmd_status` does not call `sdd`.)
  - Static/uninjected calls to route through ports: `ClaudeRunner.result` (lines 594, 1328), `os.path.getsize(log)` (line 1292), `time.sleep(POLL_SECONDS)` (line 2545).
- Watch white-box test couplings in `test_orchestrate.py`: `monkeypatch.setattr(d, "data_rel", fails)` (line 1645), `d.list = {}` (line 1658), `monkeypatch.setattr(so, "git", ...)` (line 2679), `monkeypatch.setattr(so, "detach", ...)` (lines 568, 596, 3217, 3638, 3652, 3661), and `monkeypatch.setattr(so, "Driver", ...)` (line 2951). Keep `self.list` respected by `Driver` and update the white-box patches to target the new module/port cleanly.
- What this task delivers to `sdd-fake-vcs-and-contract-tests`: a `Driver` with zero `sdd` subprocesses and full `Vcs`/`Host`/`Store`/`Runner`/`Clock`/`sleep` port injection.
- Cite `adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin` and `adr: 2026-12-17-ports-and-dst-for-sdd-testing` in `bin/sdd-orchestrate` and `orchestrate.py`.
- 2026-12-18: the criterion that `test_orchestrate.py` pass "in under ~2 minutes sequentially (even before switching to `FakeVcs`)" moved to `sdd-swappable-test-suite`, whose under-15-seconds suite criterion covers it once the suite runs on the fake ports; it takes 2m48s here (question `orchestrate-tests-time-target`).
