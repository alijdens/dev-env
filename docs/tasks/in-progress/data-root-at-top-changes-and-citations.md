---
title: A data root at the repo root hides code citations from sdd validate, and sdd changes never answers tasks
areas: [sdd/cli]
after: []
arch: []
rules: []
claimed: 2026-12-20T13:49:39-03:00 axel.lijdens@gmail.com 5bdd41 run=axel-Precision-5570:all-2
---

## Goal

In a repo whose data root is the repo itself (`sdd: .`), `sdd validate` warns about `adr:` and `rule:` citations in code as in any other repo, and `sdd changes` answers `tasks` for a range that only changed task data. Today the citation search excludes the whole data root, which is the whole repo, and `sdd changes` takes the data for living outside the repo, so it answers `code`.

## Acceptance criteria

- With the data root at the repo's top, `sdd validate` warns about a citation in a code file that names a record that doesn't exist, and not about one in a data file. A test fails when it doesn't.
- With the data root at the repo's top, `sdd changes` answers `tasks` for a range that only closes a task, and `code` for one that changes a code file. A test fails when it doesn't.

## Notes

- Found by reading the code, not reproduced: `grep_citations` and `changes` in `ai-workflow/features/sdd/lib/sdd/ops/queries.py`, called for citations from `ops/validation.py`.
- Excluding the data root can't mean excluding `.` here: the data's own directories and files (`tasks/`, `arch/`, `rules/`, ...) are what to leave out.
