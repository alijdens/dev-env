---
title: Render each feature's lib directory into .rendered/lib and ignore pycache
areas: [install]
after: []
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin, 2026-10-31-tools-load-pinned-rendered-copies, 2026-11-02-the-setup-installs-by-feature]
rules: []
spec: [sdd-library-and-dst]
claimed: 2026-12-17T17:59:34-03:00 axel.lijdens@gmail.com dd1bbf run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Extend `ai-workflow/install.sh` so features can ship importable stdlib Python packages under `<feature>/lib/`, rendered atomically into `.rendered/lib/` with the same isolation and collision guarantees as `bin/` and `skills/`, while skipping `__pycache__` directories during rendering.

## Acceptance criteria

- `install.sh` copies each selected feature's `lib/` entries into `.rendered/lib/` during `render()`, failing loudly with a clear error (leaving the existing `.rendered/` untouched) if two features provide the same top-level entry under `lib/`.
- `copy_entries` skips `__pycache__` directories (checking `-d` so only bytecode cache dirs are skipped) and prunes any nested `__pycache__` inside copied `lib/` trees using `find "$new/lib" -type d -name __pycache__ -prune -exec rm -rf {} +` (portable across GNU and BSD/macOS `find`, without hiding real errors), so running Python imports or tests in the working tree never breaks `install.sh --refresh`.
- Unselecting a feature removes its `lib/` entries from `.rendered/lib/` on re-render.
- Tests in `ai-workflow/tests/test_install.py` cover: rendering `lib/` on install, isolating `.rendered/lib/` from later working-tree edits (and feature-branch `--refresh`), removing `lib/` when a feature is deselected, failing on cross-feature `lib/` name clashes, and ignoring `__pycache__` directories present in **two** selected features simultaneously in both `bin/` and `lib/` plus nested `lib/<pkg>/__pycache__`.
- `ai-workflow/README.md` adds `lib/` to its Layout table and collision sentence (lines 14–24), and documents running `pytest` with optional `pytest-xdist` (`-n 8`) for parallel local test runs, without adding any runtime dependency to `install.sh`.

## Notes

- See `ai-workflow/install.sh` lines 4, 173–249 (`copy_entries` and `render()`): add `copy_entries "$src/lib" "$new/lib"` beside `bin/` and `shell/`, skip `__pycache__` dirs in `copy_entries` (`[[ -d "$entry" && "$(basename "$entry")" == "__pycache__" ]] && continue`), and strip nested `__pycache__` under `$new/lib` with `-prune` when `$new/lib` exists. Keep all shell syntax bash 3.2 and BSD/macOS compatible (see line 359).
- Do not add an unused `RENDERED_LIB_DIR` variable (`lib/` is neither symlinked nor added to `env.sh`).
- In `test_install.py`, also unset `AI_WORKFLOW_RENDERED_DIR` in the test `env` dict if present so ambient env vars don't cause parallel `pytest -n 8` workers to race on the same directory.
- Downstream tasks (`secrets-lib-and-fast-tests`, `sdd-lib-and-ports`) rely on `.rendered/lib/` being placed as a sibling of `.rendered/bin/` so `bin/` entrypoints can resolve `../lib` from `os.path.realpath(__file__)`.
- Cite `adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin` where `install.sh` renders `lib/`.
