---
title: Move mutating sdd commands to pure sdd.ops and enforce zero CLI/cwd leaks
areas: [sdd/cli]
after: [sdd-ops-and-cli-controller]
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin]
rules: []
spec: [sdd-library-and-dst]
claimed: 2026-12-18T00:29:14-03:00 axel.lijdens@gmail.com 5822cb run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Migrate the remaining mutating `sdd` commands into pure `sdd.ops` functions wired through `sdd.cli`'s declarative `CommandSpec` registry, remove all legacy `cmd_*` handlers, and pin zero CLI/stdout/cwd leaks across `sdd.ops` and `sdd.project` with a static test.

## Acceptance criteria

- All remaining mutating and host commands (`init`, `new`, `set_fields`, `dep`, `rm`, `link`, `unlink`, `ask`, `answer`, `defer`, `idea`, `close_idea`, `adr`/`rule` (`create_record`), `spec`, `accept`, `retire`, `start`, `ship`, `release`, `done`, `escalate`, `host`, `doc new`) live as pure Python functions in `sdd.ops` with structured return values (returning warnings/status notes on the result rather than printing directly to stdout/stderr).
- Builtin-shadowing names are avoided (`set_fields`, never `set`).
- Every CLI subcommand in `sdd.cli` (all 46, with CLI-only `orchestrate` pass-through using `add_help=False` and `nargs=argparse.REMAINDER`) is declared in `COMMANDS`, and `test_cli.py` validates every `CommandSpec`'s parameter binding against its `sdd.ops` signature via `inspect.signature`.
- A static AST test in `test_cli.py` asserts that no module under `lib/sdd/ops` or `lib/sdd/project.py` imports `argparse` or references `print`, `sys.exit`, `os.getcwd`, or `sys.argv`.
- `sdd.ops.start` accepts an optional `run_id: str | None = None` parameter (defaulting to `os.environ.get("SDD_RUN")` at the CLI boundary) rather than reading env vars deep inside domain logic.
- All tests in `test_sdd.py`, `test_cli.py`, and `test_orchestrate.py` pass with identical CLI outputs, help strings, and exit codes.

## Notes

- Prerequisite `sdd-ops-and-cli-controller` delivers the `CommandSpec`/`ArgSpec` framework, `test_cli.py`, and all read-only `sdd.ops` functions.
- Watch these subtle mutating-command quirks on `origin/main`:
  - `set --areas` uses `nargs="*", action="extend", default=None` (`None` = unchanged, `[]` = clear), distinct from other `--areas` flags (`nargs="+"`).
  - `set --user-review` is tri-state (`nargs="?", const=CLEAR, default=None`: `None` = unchanged, `CLEAR` = remove, `""` = error, text = set).
  - `warn_amended()` (called from `cmd_record` & `cmd_link`, `bin/sdd:957-960`) prints to `stderr` — return as structured warnings on the result.
  - Helpers that previously printed to `stdout` mid-mutation (`sync_with_main` lines 1102–1117, `delete_records` lines 1900–1917, `start_branch` lines 3339–3362) must return structured messages for the CLI formatter.
  - `done` (`bin/sdd:3433`) checks whether `proj.root`'s git toplevel equals the code repo's toplevel to decide local move vs separate-data-repo PR — pass explicit `code_repo` instead of `try_toplevel()`.
  - `host` positional `args` (`nargs="*"`) must not collide with a `Namespace` variable named `args`, and preserves `HOST_VERBS` optional `?` arity validation (`pr-merge <pr> [head]`).
- What this task delivers to `orchestrate-in-process-sdd`: complete, pure `sdd.ops` coverage including `done` and `ship`, with zero CLI/subprocess coupling inside `lib/sdd/`.
