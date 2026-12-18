---
title: The default suite can't run in under 15s within sdd-swappable-test-suite: what target holds?
tasks: [sdd-swappable-test-suite, default-suite-under-15s]
arch: [2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
blocks: [sdd-swappable-test-suite]
asked: 2026-12-18
answered: 2026-12-18
---

## Question

`sdd-swappable-test-suite`'s criterion "Default `pytest ai-workflow/tests ai-workflow/features` passes in **under 15 seconds** (sequential or `-n 8`)" isn't met by its PR, and can't be within the task's areas (`sdd/cli`, `sdd/orchestrate`). Which target holds?

- **A.** Only the sdd suite (`ai-workflow/features/sdd`) is held to a time target, with `-n 8`; the PR stands as it is, and `core`'s test time becomes a tech-debt task.
- **B.** Keep "the whole default suite under 15s", and widen this task (or add one before its merge) to speed up `core/tests/test_secrets.py` and the sdd suite further.
- **C.** Another number (e.g. the sdd suite under ~20s with `-n 8`, the whole suite under ~60s sequential).

## Context

Measured on the PR's branch, on a machine other sessions loaded at the same time (load average 7–23 on 20 cores), so the numbers vary by run:

- The whole default suite: 901 passed, about 100s sequential (8m44s before the PR), and 36s with `-n 8` (`pytest-xdist` isn't installed here; measured in a scratch venv).
- Outside the task's areas: `core/tests/test_secrets.py` takes 22–51s sequential, the most of any file; its `test_files_the_person_named_are_read_before_the_repositorys_own` alone takes ~13s on an idle machine (the redaction scans five ~1 MB env files, ~1M lines, each name checked against ~15 `fnmatch` patterns: `secrets redact` under cProfile). With `-n 8`, that one test is the floor of the whole run. `ai-workflow/tests/test_install.py` adds ~5s.
- The sdd suite (`ai-workflow/features/sdd`, 677 tests): 40s sequential, 16s with `-n 8`. Of the per-test time summed over a sequential run: `test_orchestrate.py` 14s (the in-memory `Driver` ticking through each scenario, ~50ms a test), `test_cli.py` 10s (real executables and git), `test_vcs_contract.py` 8s and `test_fakes.py` 6s (the git half, and a test that starts pytest three times), `test_sdd.py` 6s.

Assumed meanwhile: the PR delivers the migration and the rest of the criteria as written (both `--real-vcs` and `SDD_TEST_VCS=git` pass), with this criterion unmet; if the answer is B, the speed work comes on top of it.

## Answer

**Accept for now.** PR #117 stands as it is: its "under 15 seconds" criterion is dropped from `sdd-swappable-test-suite`, with a dated line in the task's Notes saying it moved to the tech-debt task `default-suite-under-15s`. That task brings the whole default suite under 15 seconds with `-n 8`, starting with `core/tests/test_secrets.py`, which holds the floor of a parallel run, and the slowest sdd files. Speeding up the secrets tests alone wouldn't get there: the sdd suite took 16s with `-n 8` by itself.
