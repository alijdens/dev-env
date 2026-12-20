---
title: Split secrets into a stdlib library under core/lib and run its tests in-process
areas: [core/secrets]
after: [install-feature-lib]
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin]
rules: []
spec: []
claimed: 2026-12-20T16:11:39-03:00 axel.lijdens@gmail.com d75533 run=axel-Precision-5570:all-2
---

## Goal

Apply the thin-entrypoint + stdlib library pattern to `core`'s `secrets` tool (`bin/secrets` + `lib/secrets_cli/`) and switch `test_secrets.py` to run in-process, validating the `lib/` rendering pipeline end to end and cutting `test_secrets.py` from ~2 minutes to ~1–2 seconds.

## Acceptance criteria

- Domain and CLI logic from `ai-workflow/features/core/bin/secrets` lives in `ai-workflow/features/core/lib/secrets_cli/` (using `secrets_cli`, never `secrets`, so prepending `../lib` to `sys.path[0]` cannot shadow Python's stdlib `secrets` module).
- `ai-workflow/features/core/bin/secrets` is a thin executable entrypoint (~15–25 lines) that computes `../lib` from `os.path.realpath(__file__)`, inserts it at `sys.path[0]`, and exits with `secrets_cli.main(sys.argv[1:])`.
- `secrets_cli` separates domain functions from CLI parsing/printing (`main(argv)` returns exit code `0`/`1` and does not call `sys.exit()`), preserving every existing flag, help text, redaction behavior, config error, and exit code.
- `ai-workflow/features/core/tests/test_secrets.py` runs its existing test cases in-process via `secrets_cli` (clearing `load_config.cache_clear()` and isolating `os.environ`/`cwd`/`stdin`/`stdout`/`stderr` per call), plus keeps 3–4 real subprocess smoke tests (using `[sys.executable, str(SECRETS), ...]`) covering `--help`, `redact` over real stdin, and non-zero exit on invalid config.
- A test verifies that an installed `.rendered/bin/secrets` loads `.rendered/lib/secrets_cli` even when `PYTHONPATH` points to a different checkout, and that `import secrets` inside Python still resolves Python's stdlib `secrets` module.
- Full `pytest ai-workflow/features/core/tests/test_secrets.py` passes in under 5 seconds.

## Notes

- Prerequisite `install-feature-lib` delivers `.rendered/lib/` rendering in `install.sh`.
- `ai-workflow/features/core/bin/secrets` is 554 lines; `main(argv)` already accepts `argv` and returns `int` (lines 542–554), and its only module-level cache is `@functools.lru_cache(maxsize=None)` on `load_config()` (line 268).
- Watch out for `TestHelp` in `test_secrets.py` (lines 55–80) which asserts exact help output length and wording, and `test_secrets.py` tests using `stdin` / `SECRETS_CONFIG` / `XDG_CONFIG_HOME` / `cwd`.
- Remember `bin/secrets` runs under the `redact-secrets` plugin too — verify `secrets redact` behavior is completely unchanged.
- Cite `adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin` in the `bin/secrets` entrypoint where it prepends `../lib` to `sys.path[0]`.
