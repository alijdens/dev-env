---
title: Extract sdd into a stdlib package with Vcs/Host ports and in-process tests
areas: [sdd/cli, sdd/hosting]
after: [install-feature-lib]
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin, 2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
spec: [sdd-library-and-dst]
claimed: 2026-12-17T18:06:45-03:00 axel.lijdens@gmail.com 62bc6f run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Extract `ai-workflow/features/sdd/bin/sdd` into an importable stdlib Python package under `ai-workflow/features/sdd/lib/sdd/` with `Vcs` and `Host` port protocols (`GitVcs`, `GitHubHost`), `Project.snapshot()`, and an in-process `sdd.cli.invoke()` entrypoint so `test_sdd.py` runs in-process instead of spawning ~1,230 shebang Python subprocesses.

## Acceptance criteria

- `ai-workflow/features/sdd/lib/sdd/` exists as a stdlib-only Python package containing `errors.py` (`Error`, `Unreachable`, `EXIT_UNREACHABLE`, `NETWORK_RE`, `REF_LOCK_RE`, `retry_seconds`, `on_network`), `ports.py` (`Vcs` and `Host` protocols + `GitVcs` and `GitHubHost` adapters), `project.py` (`Project`, `RevProject`, `Snapshot`, `Graph`, `Loaded`, models, frontmatter/link helpers), `cli.py` (command implementations, `invoke()`, `main()`), and `__init__.py` re-exporting the public types. (Defer `Store`/`FileStore` to `orchestrate-in-process-sdd`, where the real multi-file store lives.)
- `ai-workflow/features/sdd/bin/sdd` is a thin executable entrypoint (~20 lines) that resolves `../lib` from `os.path.realpath(__file__)`, inserts it at `sys.path[0]`, and runs `sdd.cli.main()`.
- `Project.open(vcs, override_dir=None)` resolves root and mode once and `Project.snapshot()` loads tasks, questions, ideas, records, and specs once into an immutable `Snapshot` (with `RevProject.snapshot()` reading only from its git `rev`, never falling back to the working tree). A unit test with a counting `Vcs` wrapper proves repeated queries on one `Snapshot` make zero extra `git` or filesystem calls.
- Every `git` and `gh` call in `lib/sdd/` goes through `GitVcs` (with `for_path(path)` for separate data repos, worktrees, and the tooling repo) and `GitHubHost` — zero direct `subprocess.run(["git"|"gh", ...])` outside `ports.py`. `Project` file reads/writes also route through `Vcs` (`read_file`, `list_files`, `write_file`, `move_file`, `remove_file`, `exists`, `is_dir`, `batch_read_blobs`) so downstream fakes drop in cleanly.
- All three `__file__`-relative sites are fixed for `lib/sdd/`: `cmd_round` locates `docs/sdd/dispatch.md` via `../..` (or package install root), `cmd_ship` (`bin/sdd:3389`) validates in-process instead of spawning `subprocess.run([sys.executable, __file__, ..., "validate"])`, and `tooling_url` (`bin/sdd:1546`) still queries the tooling repo rather than caller `cwd`.
- Every `os.getcwd()` leak in `bin/sdd` (`cmd_validate`'s `os.path.relpath(..., start=cwd)`, `citations` relative `--path`, `find_project`/`cmd_init` relative `--dir`/`--local`, `agent_files_text`, `host`) uses explicit `cwd`; a test invokes `sdd.cli.invoke(..., cwd=repo)` while process `os.getcwd()` is an unrelated directory and verifies identical output.
- `sdd.cli.invoke(argv, cwd=None, vcs=None, host=None)` returns a `CompletedProcess`-like result `(returncode, stdout, stderr)`, catches `SystemExit` (normalizing `None`→`0`, `int`→`code`, `str`→stderr+`1`), `Unreachable`→`75`, and `Error`→`1`, and leaves `sys.argv`/`os.getcwd()` untouched.
- `start_branch` (`bin/sdd:3353`) uses `retry_seconds()` (`SDD_RETRY_SECONDS`) instead of hardcoded `time.sleep(2)` so tests don't pay a 4-second wall-time floor.
- `ai-workflow/features/sdd/tests/test_sdd.py` switches its `run()` helper to `sdd.cli.invoke([*map(str, args)], cwd=cwd)` (leaving `host=None` so existing PATH fake `gh` and `nogh` tests stay green), updates `test_round_names_the_installed_dispatch_rules` (`test_sdd.py:2970`) to copy `lib/sdd/` beside `bin/sdd`, and adds a thin real-subprocess smoke suite (`[sys.executable, str(TASKS), ...]`) covering entrypoint wiring, exit codes `0`/`1`/`2`/`75`, `orchestrate` delegation, and `.rendered/lib/sdd` isolation under ambient `PYTHONPATH`.
- All tests in `test_sdd.py` and `test_orchestrate.py` pass.

## Notes

- Prerequisite `install-feature-lib` delivers `.rendered/lib/` rendering in `install.sh`.
- On `origin/main`, `bin/sdd` is 3,909 lines: `Error`/`Unreachable` (282), `Graph` (462), `Project` (513), `RevProject` (628), `Loaded` (676), `HOST_VERBS`/`HOSTS` (1159–1329), `tooling_url` (1546), `citations` (1954), `cmd_validate` (3163), `start_branch` (3353), `cmd_ship` (3389), `cmd_round` (3536), `cmd_orchestrate` (3550).
- `GitVcs` must keep a batch blob-read method (`git cat-file --batch`) that does not create worktrees so `test_blockers_main_reads_git_objects_without_a_worktree` (`test_sdd.py:2431-2449`, which sabotages `.git/worktrees` and tests UTF-8 byte lengths) keeps passing.
- `GitHubHost` returns structured Python types (`list[int]`, `str` normalized `pr_state` in `merged`/`closed`/`conflict`/`failed <names>`/`behind`/`waiting`/`open`, `list[dict]` comments, etc.) and preserves `on_network` (2 attempts) and `gh_pr_merge` (3 attempts) retry counts. `cmd_host` formats those structured values back into the exact raw CLI text `sdd host` prints today.
- `cmd_orchestrate` (`bin/sdd:3550`) calls `os.execv()` on sibling `bin/sdd-orchestrate`; when invoked via `invoke(["orchestrate", ...])`, either subprocess it or disallow in-process exec so tests cannot replace the pytest process.
- Leave separating individual `cmd_*` functions into pure `sdd.ops` and the declarative `CommandSpec` registry for `sdd-ops-and-cli-controller` and `sdd-mutating-ops-and-cleanup`.
- Cite `adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin` and `adr: 2026-12-17-ports-and-dst-for-sdd-testing` in `bin/sdd` and `ports.py`.
- 2026-12-17: the criterion "`test_sdd.py` dropping from ~6–12 minutes to under ~20 seconds sequentially (~3–6s with `pytest -n 8`)" moved to `sdd-swappable-test-suite`, whose under-15-seconds suite criterion covers it once `FakeVcs`/`FakeHost` replace real `git` (question `sdd-lib-timing-criterion`).
