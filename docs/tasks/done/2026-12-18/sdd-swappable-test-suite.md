---
title: Migrate test_sdd and test_orchestrate onto the swappable FakeVcs/--real-vcs backend
areas: [sdd/cli, sdd/orchestrate]
after: [sdd-fake-vcs-and-contract-tests]
arch: [2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
spec: [sdd-library-and-dst]
claimed: 2026-12-18T10:28:48-03:00 axel.lijdens@gmail.com 61f66d run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Migrate `test_sdd.py` and `test_orchestrate.py` (including `World` and scripted test agents) onto `conftest.py`'s swappable backend fixture so default `pytest` runs against `FakeVcs` + `FakeHost` + `MemoryStore` while `pytest --real-vcs` / `SDD_TEST_VCS=git` runs the exact same suite against real `GitVcs` + `FileStore`.

## Acceptance criteria

- `test_sdd.py` and `test_orchestrate.py` route all test setup, assertions, and scripted agent worktree edits through the `Vcs`, `Host`, and `Store` fixtures from `conftest.py` (no raw `git` subprocesses, raw `.git/` reads, `Path(call.cwd)` direct writes, or `os.rename` remote-cutting in backend-agnostic tests).
- Truly git-internal or OS-process-specific tests (such as `.git/worktrees` sabotage for `RevProject`, old `git check-attr` shim, `ClaudeRunner.busy` process checks, and real-`git` + subprocess CLI E2E smoke tests) live cleanly in `test_vcs_contract.py` or `test_cli.py` and always run against real `git`/OS on every `pytest` run.
- Tests relying exclusively on fake fault-injection hooks carry `@pytest.mark.fake_only` so they skip cleanly under `--real-vcs`.
- Default `pytest ai-workflow/tests ai-workflow/features` passes with zero regressions across all 619+ tests.
- Both `pytest --real-vcs ai-workflow/features/sdd/tests` and `SDD_TEST_VCS=git pytest ai-workflow/features/sdd/tests` pass cleanly, confirming zero drift between `FakeVcs` and `GitVcs` across the full suite.

## Notes

- Prerequisite `sdd-fake-vcs-and-contract-tests` delivers `FakeVcs`, `FakeHost`, `MemoryStore`, `test_vcs_contract.py`, and `conftest.py`'s `--real-vcs` / `SDD_TEST_VCS=git` fixtures.
- Watch out for direct filesystem/git hooks currently inside `test_orchestrate.py`:
  - `World.planner` clone, `cut_remote()` (`os.rename`), `fetches-to-fail` PATH shim, `monkeypatch.setattr(so, "git", ...)`, 20+ direct `.git/sdd-orchestrate/<run>/run.json` reads, `.git/info/exclude` writes, and scripted agents writing `Path(call.cwd) / ...` — switch these to `Vcs`/`FakeVcs`/`Store` methods (fault hooks on `Vcs`/`Host` for outages; `store.read("run.json")` for run state).
  - Ensure `Driver` worktree checks (`os.path.isdir(wt)`, `os.path.lexists(wt)`, `shutil.copy2` in `ship_question`) go through `Vcs` so `FakeVcs` needs no real directories on disk.
- Keep the reduced-scope real-`git` + real-subprocess E2E suite in `test_cli.py` lean (a few representative end-to-end scenarios covering `sdd` CLI, `sdd orchestrate` CLI, and `.rendered/` isolation) so default `pytest` stays comfortably under 15 seconds.
- What this task delivers to `orchestrate-dst-harness`: a fully in-memory `Driver` + `World` foundation with zero filesystem/git assumptions.
- Cite `adr: 2026-12-17-ports-and-dst-for-sdd-testing` where `test_orchestrate.py` / `test_sdd.py` wire the swappable backend.
- 2026-12-18: the criterion that the default `pytest ai-workflow/tests ai-workflow/features` pass in under 15 seconds (sequential or `-n 8`) moved to the tech-debt task `default-suite-under-15s`; it takes about 100s sequential and 36s with `-n 8` here (question `default-suite-15s-target`).
