---
title: Add FakeVcs/FakeHost/MemoryStore, contract parity tests, and --real-vcs fixture plumbing
areas: [sdd/cli, sdd/hosting, sdd/orchestrate]
after: [orchestrate-in-process-sdd]
arch: [2026-12-17-ports-and-dst-for-sdd-testing, 2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-library-and-dst]
claimed: 2026-12-18T09:27:26-03:00 axel.lijdens@gmail.com b84c58 run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Implement in-memory `FakeVcs`, `FakeHost`, and `MemoryStore` adapters for `sdd.ports`, pin `FakeVcs` ↔ `GitVcs` parity with a shared contract test suite (`test_vcs_contract.py`), and add `conftest.py`'s `--real-vcs` / `SDD_TEST_VCS=git` swappable backend plumbing and fast/isolated `GitVcs` test env.

## Acceptance criteria

- `ai-workflow/features/sdd/tests/fakes.py` provides `FakeVcs`, `FakeHost`, and `MemoryStore` implementing every method on `sdd.ports.Vcs`, `Host`, and `Store`:
  - `FakeVcs` models commits, branches, bare remotes, refs, worktrees (including branch-checkout lock enforcement across worktrees and `worktree_prune`), `.gitignore`/`.git/info/exclude`, `.gitattributes` at historical commits (`linguist-generated`), 3-way squash merge and conflict detection returning conflicting paths, `rev` tree reads (`HEAD`, `origin/main`, `refs/...`, `FETCH_HEAD`, `~1`, `^{commit}`, `^{tree}`), `--force-with-lease` CAS, ref deletion, separate data repos, local mode, ref-namespace prefix collisions (e.g. `refs/sdd/resume/a/q` blocking `refs/sdd/resume/a` and `refs/remotes/origin/c/x` blocking `c`), and deterministic `Unreachable` fault-injection hooks on `fetch`/`push`/`ls_remote`.
  - `FakeHost` models PRs, normalized `pr_state` strings (`merged`, `closed`, `conflict`, `failed <names>`, `behind`, `waiting`, `open`), auto-merge holds, check failures, comments, and per-verb transient/sustained `Unreachable` fault injection — talking exclusively through the active `Vcs` protocol (never `FakeVcs` internals) so it works identically with `FakeVcs` and with `GitVcs` under `--real-vcs`.
  - `MemoryStore` (backed by a shared in-memory `RunsRegistry`) implements the full multi-file `Store` protocol (`run.json`, `control.json` + `mtime`, `status.json`, `report.md`, agent log sizes/contents, sibling-run discovery) and JSON-round-trips every `read()`/`write()` via `json.dumps`/`json.loads`.
- `ai-workflow/features/sdd/tests/test_vcs_contract.py` runs identical contract assertions against **both** `GitVcs` (real `tmp_path` repos) and `FakeVcs` on every `pytest` run, covering worktree isolation/branch-locks/prune, ref-prefix collisions, squash merges, 3-way conflict file lists, `read_file`/`list_files`/`batch_read_blobs` at `rev`, `changed_files`/`diff_numstat`, `check_attr` at historical base, `ls_remote`, `--force-with-lease` CAS, `mktree`/`commit-tree`, `for_each_ref`/`update_ref`, `.gitignore`/`.git/info/exclude`, separate data repo, and local mode.
- `ai-workflow/features/sdd/tests/conftest.py` registers `--real-vcs` (and `SDD_TEST_VCS=git`), the `@pytest.mark.fake_only` marker (auto-skipped under `--real-vcs`), and shared backend factory fixtures returning `(vcs, host, store_factory)`.
- Under `GitVcs` test fixtures, `git` runs with `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_COUNT=2`, `GIT_CONFIG_KEY_0=gc.auto`, `GIT_CONFIG_VALUE_0=0`, `GIT_CONFIG_KEY_1=core.fsync`, `GIT_CONFIG_VALUE_1=none` (via env vars — never prepending `-c` CLI args, which would shift `$1` in git wrapper tests).
- `pytest ai-workflow/features/sdd/tests/test_vcs_contract.py` passes cleanly for both `git` and `fake` backends in a few seconds.

## Notes

- Prerequisite `orchestrate-in-process-sdd` delivers the complete `Vcs`, `Host`, and `Store` protocols used by both `sdd` and `sdd.orchestrate`.
- Leave migrating the 355 existing tests in `test_sdd.py` and `test_orchestrate.py` onto the swappable fixture for the next task (`sdd-swappable-test-suite`) so this PR stays focused on building rock-solid fakes, proving `GitVcs` ↔ `FakeVcs` contract parity, and verifying `conftest.py` plumbing.
- Pay special attention to `small_final_fix` (`test_sdd.py:2711-2736`, comparing `merge-tree` output against commit tree to tell clean `main` merges from hand-resolved conflicts) and `Driver.conflicts()` (`merge-tree --write-tree --name-only` returning exact conflicting file paths): pin both in `test_vcs_contract.py`.
- Cite `adr: 2026-12-17-ports-and-dst-for-sdd-testing` in `fakes.py`, `conftest.py`, and `test_vcs_contract.py`.
