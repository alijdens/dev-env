---
title: Starting an ended run again by its name keeps its settings and tasks
areas: [sdd/orchestrate]
after: []
arch: [2026-12-01-run-settings-default-per-repo-chosen-per-run]
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-09T18:37:22-03:00 axel.lijdens@gmail.com 421a21
---

## Goal

`sdd orchestrate start --run <name>` on a run that ended starts it again with what the user chose for it: its settings and its scope, with the flags given replacing them. Today it starts a different run under the same name, with the repo's lines or the built-in defaults and every ready task, and deletes the ended run's report, saying nothing (ADR `2026-12-01-run-settings-default-per-repo-chosen-per-run`, as restated).

Seen 2026-12-09, run `today-follow-ups` (`--concurrency 4 --merge all --approve no --review-area none`, 10 slugs, 9 more added): it ended `done` with six PRs held on questions. Once two were answered, `start --detach --run today-follow-ups` came back with `merge=none`, `approve=yes`, concurrency 1 and every ready task: it marked a PR approved, began an unrelated task, and its report of 15 merged and 6 held tasks was deleted. Its output was the same as a resume's.

## Acceptance criteria

- Starting an ended run's name again takes, for each setting (merge policy, approval, concurrency, review areas, models, budget, re-plan limit), the flag given, else the ended run's value. The scope is the slugs or targets given, else the ended run's: its named slugs plus the tasks added to it, or its targets (with those added as targets). A run that covered every task covers every task again, plus what was added to it. Slugs or targets given replace the whole stored scope, added tasks included. A stored slug or target that is no longer a task on main is dropped, with a line on stderr naming it, instead of failing the start. Tests: an ended run started again with no flags has its settings and scope; one started with `--merge low` and slugs has those and keeps the other settings.
- A task the ended run named or targeted and held is taken on once its question is answered, as for named tasks today. Test: a named task the ended run held, whose question is answered, is taken on by the run started again under the name. (Held tasks of a run over every task aren't in its scope as todo tasks are; covering them is `held-tasks-of-ended-runs-adopted`.)
- It starts afresh over that scope: a new budget count, a new `started`, and the ended run's tasks not carried as this run's (each task's state comes from main and the host, as at any start; a held task's earlier time and agents aren't carried over).
- It says on stderr that it starts the ended run again with its earlier settings, listing them and how many tasks or targets it covers, which flags replaced them, and where the ended run's report now is.
- The ended run's report is kept, not deleted: moved aside under a name that doesn't collide with an earlier one (e.g. `report-1.md`, `report-2.md`). Test: two restarts keep both earlier reports.
- A name that has no run yet, and an unfinished run's name, behave as today (new run; resume with its settings standing).
- `orchestrating.md` ("`start --run <name>` resumes ..."), the `start` command's help for `--run`, and the `sdd-orchestrate` skill's step 2 say what starting an ended run's name does: it goes on over the same tasks with the same settings, for instance once held questions are answered. The spec `sdd-orchestrate`, "A run's scope is the user's", says the same in a line, with a `Why:` citing the 2026-12-09 run.

## Notes

- Code: `cmd_start` in `ai-workflow/features/sdd/bin/sdd-orchestrate` resumes only when the stored run has no `finished`; otherwise it builds the settings from the flags, the repo's config (`sdd config`) and the built-in defaults, and removes `status.json` and `report.md` from the run's state directory. `Driver.start` fills `allowed` from `settings["slugs"]`, else every todo, tech-debt and bug task; `add` keeps added slugs in `run["added"]` (named, so their `needs` don't skip them) and added targets in `settings["targets"]`. The ended run's `run.json` holds `settings`, `added` and `targets`.
- The start parser's defaults (`--concurrency 1`, `--merge none`, `--approve yes`, `--replan-limit`) make a flag given at its default look like no flag: they need to default to "not given" (e.g. `None`) and be resolved in `cmd_start`, so an ended run's `--merge all` isn't replaced by a default the user didn't type.
- Models: the ended run's stored models already took the repo's `sdd-models:` at its start; per the restated ADR they win over the repo's line now, and a `--model-*` flag replaces one.
- Merge policy, approval and concurrency have no repo line yet (`sdd config` reports only models and review areas), so for them it's the flag, else the ended run's value, else the built-in default.
- `Driver.start` needs the added slugs passed in, to seed `allowed` and `run["added"]` (so their `needs` still don't skip them).
- The detached child re-runs `start --run <name>` on the run just set up, which isn't finished, so it resumes as today.
- Tests in `ai-workflow/features/sdd/tests/test_orchestrate.py`. `world.driver()` calls `Driver.start` directly and keeps the state elsewhere; `cmd_start` reads `<repo>/.git/sdd-orchestrate/<name>`, so these tests drive `so.main()` with argv and `--detach` (with `detach` monkeypatched), as the test of `--review-area` does, and make the ended run under that path.
