---
title: Concurrent install.sh --refresh renders clobber each other and briefly remove .rendered
areas: [install]
after: []
arch: []
rules: []
---

## Goal

Two `install.sh --refresh` runs at once (the git hooks start one on every checkout, so on every `git worktree add` in the repo while the main checkout is on the default branch) each leave a complete installed copy, and a session reading `.rendered` meanwhile always finds one.

## Acceptance criteria

- Several refreshes started together all exit 0 and leave `.rendered` complete, with no `.rendered.new` or `.rendered.old` behind.
- Throughout concurrent refreshes, `.rendered/bin/sdd` and the rendered skills exist at every moment.

## Notes

`render()` in `ai-workflow/install.sh` builds into the fixed `$RENDERED_DIR.new`, starts with `rm -rf "$new" "$old"` and swaps with `mv "$RENDERED_DIR" "$old"; mv "$new" "$RENDERED_DIR"`, without a lock. A second run's `rm -rf` deletes the tree the first is copying into, and between the two `mv`s `.rendered` doesn't exist, so an agent that runs `sdd` or loads a skill then fails. Seen while sdd-lib-and-ports ran `sdd --main` and `sdd release`, which add throwaway worktrees, in parallel: some failed spuriously.
