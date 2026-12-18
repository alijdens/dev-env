---
title: Bring the default test suite under 15 seconds with -n 8
areas: [core/secrets, sdd]
after: [sdd-swappable-test-suite]
arch: [2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
claimed: 2026-12-18T17:21:12-03:00 axel.lijdens@gmail.com d4d99b run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

The default `pytest ai-workflow/tests ai-workflow/features` passes in under 15 seconds with `-n 8`. `sdd-swappable-test-suite` was meant to get there but couldn't within its areas, and the answer to `default-suite-15s-target` moved the target here: "accept for now and focus on the other tests in a followup task".

## Acceptance criteria

- Default `pytest ai-workflow/tests ai-workflow/features` passes in under 15 seconds with `-n 8` on an idle machine, with no test dropped or skipped to get there.
- `core/tests/test_secrets.py` no longer holds the floor of a parallel run: no single test in it takes more than a few seconds.

## Notes

- Measured on `sdd-swappable-test-suite`'s PR #117, on a loaded machine (question `default-suite-15s-target`, Context): the whole suite took ~100s sequential and 36s with `-n 8`.
  - `core/tests/test_secrets.py` takes 22–51s sequential. `test_files_the_person_named_are_read_before_the_repositorys_own` alone takes ~13s idle: the redaction scans five ~1 MB env files (~1M lines), each name checked against ~15 `fnmatch` patterns (`secrets redact` under cProfile).
  - The sdd suite: 40s sequential, 16s with `-n 8`. Summed per file: `test_orchestrate.py` 14s, `test_cli.py` 10s, `test_vcs_contract.py` 8s, `test_fakes.py` 6s (one test starts pytest three times), `test_sdd.py` 6s.
  - `ai-workflow/tests/test_install.py` adds ~5s.
- Smaller fixtures in the secrets test may be enough, unless the redaction itself is slow on real env files; in that case it's a speed fix in `secrets`, not in the test.
