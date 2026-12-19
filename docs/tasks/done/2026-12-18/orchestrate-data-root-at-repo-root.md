---
title: A data root at the repo root makes the orchestrator treat the data as a separate repo
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
claimed: 2026-12-18T20:59:05-03:00 axel.lijdens@gmail.com 1252fa run=axel-Precision-5570:orchestrate-change-concurrency
---

## Goal

A repo whose data root is the repo itself (`sdd: .` in its agent file, as `sdd init .` writes) is run by `sdd orchestrate` like any repo with its data inside. Today the driver takes the data root for a separate data repo when it equals the repo's top directory, and silently skips what it does only for in-repo data:
- spotting changes on main to a task in flight, and cleaning up questions;
- shipping a held question to main;
- telling whether another run claimed a task, which widens the window for two runs to pick the same one;
- telling a retaken task what changed since it was dropped.
It also runs an extra `sdd done --merge` after a merge.

Raised by Cursor Bugbot on PR #111 and confirmed on main. It predates the move of the driver into `lib/sdd`: the old script made the same check.

## Acceptance criteria

- A data root equal to the repo's top directory counts as inside the repo, with an empty relative path, and every step above behaves as for a data root under a subdirectory.
- A test fails when a run over a repo set up with its data root at the top directory treats it as a separate data repo.

## Notes

- `Driver.data_rel` in `ai-workflow/features/sdd/lib/sdd/orchestrate.py` checks `root.startswith(top + os.sep)`, which misses `root == top`. Its callers use `None` to mean "the data lives elsewhere", so check how each one builds paths from the relative path: an empty one, or `.`, must give the repo's own paths.
- `MARKER_RE` in `ai-workflow/features/sdd/lib/sdd/project.py` accepts `sdd: .`.
