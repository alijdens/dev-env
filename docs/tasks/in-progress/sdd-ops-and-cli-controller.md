---
title: Build declarative sdd.cli controller and move read-only queries to pure sdd.ops
areas: [sdd/cli]
after: [sdd-lib-and-ports]
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin]
rules: []
spec: [sdd-library-and-dst]
claimed: 2026-12-17T23:07:57-03:00 axel.lijdens@gmail.com d08c4c run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Build the declarative stdlib-only `CommandSpec` / `ArgSpec` CLI controller in `sdd.cli` with a cached `build_parser()`, and extract all read-only / query `sdd` operations into pure Python functions under `sdd.ops` (zero `argparse`, `print`, `sys.exit`, or implicit `os.getcwd`).

## Acceptance criteria

- `sdd.cli` implements the declarative `ArgSpec` + `CommandSpec` controller (supporting `nargs`, `const`, `dest`, `metavar`, `type`, `required`, `choices`, `mutex_group`, `help`, `json_help`, `fixed_kwargs`, `allows_main`, `add_help`, `exit_code`, and immutable defaults `None`/`()` — never mutable `default=[]`) with `@functools.lru_cache` on `build_parser()`.
- All read-only / query commands (`root`, `config`, `list_tasks`, `ready`, `show`, `brief`, `cost`, `blockers`, `questions`, `ideas`, `adrs`/`rules`, `validate`, `checks`, `areas`, `context`, `escalations`, `stale`, `review_round`, `doc list`/`doc check`, `changes`, `render`) live as pure Python functions in `sdd.ops` (e.g. a small `lib/sdd/ops/` subpackage re-exported from `sdd.ops`), accepting explicit `Project`/`Snapshot` (plus `code_repo`/`Host` where needed) and returning structured dataclasses/dicts (carrying any `warnings` on the result rather than printing to `sys.stderr`).
- Builtin-shadowing names are avoided (`review_round`, never `round`).
- `brief_parts` / `brief_costs` render `show` and `checks` text via pure string-returning formatters shared with `sdd.cli` (removing `printed()` / `contextlib.redirect_stdout`), and the `BRIEF_MAX` (28,000-byte) tempfile spill lives in the CLI formatter rather than inside `sdd.ops.brief`.
- `blockers --main` preserves its `RevProject` worktree-free fast path and uses `default=argparse.SUPPRESS` on the subparser `--main` flag so `sdd --main blockers` isn't clobbered to `False`.
- `cmd_ready` continues writing warnings to `stderr` even when `--json` is passed, and `validate`/`stale`/`doc check` continue returning exit code `1` without raising `Error`.
- `ai-workflow/features/sdd/tests/test_cli.py` verifies:
  - every migrated `CommandSpec`'s `ArgSpec.param` + `fixed_kwargs` matches its bound `sdd.ops` function signature via `inspect.signature`;
  - repeat parses on the cached parser never leak state across invocations;
  - flag defaults, mutex groups, `--json` help strings, stderr warnings, and exit codes (`0`, `1`, `2`, `75`) match existing behavior.
- All tests in `test_sdd.py`, `test_cli.py`, and `test_orchestrate.py` pass with identical help text, `--json` payloads, TSV outputs, and exit codes.

## Notes

- Prerequisite `sdd-lib-and-ports` delivers `lib/sdd/` (`errors.py`, `ports.py`, `project.py` with `Project.snapshot()`, and `sdd.cli.invoke()`).
- Keep the remaining mutating commands wired to legacy handlers inside `sdd.cli` during this PR so the diff stays cleanly scoped; `sdd-mutating-ops-and-cleanup` migrates those next.
- Watch every subtle CLI detail on `origin/main` (`bin/sdd` lines 3557–3906):
  - Each of the 6 `--json` commands (`config`, `list`, `ready`, `round`, `questions`, `blockers`) has a distinct `--json` help string (`json_help`).
  - `doc` allows `--main` for `list`/`check` but forbids it for `doc new` (`allows_main` callable).
  - `adrs` fixes `all=True` and adds `--amended`; `rules` takes `--all` without `--amended` (`fixed_kwargs`).
  - `validate` skips code-citation scanning and agent-file freshness checks when `--dir` is explicitly given (used by `ship`).
  - Mid-computation stderr warnings exist in `cmd_ready` (cycle warning at line 2384), `toward()` (lines 2419, 2448, 2452), and `rereview_parts()` (line 2619).
- What this task delivers to `sdd-mutating-ops-and-cleanup` and `orchestrate-in-process-sdd`: the declarative `CommandSpec` controller, cached `build_parser()`, `test_cli.py`, and all read-only `sdd.ops` functions (`list_tasks`, `ready`, `questions`, `blockers`, `escalations`, `review_round`, `config`, `root`, `validate`).
- Cite `adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin` in `sdd.cli`.
