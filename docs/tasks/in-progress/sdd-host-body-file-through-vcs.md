---
title: Read sdd host's --body-file through the Vcs instead of open()
areas: [sdd/hosting]
after: [sdd-swappable-test-suite]
arch: [2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
claimed: 2026-12-20T16:05:14-03:00 axel.lijdens@gmail.com aa7474 run=axel-Precision-5570:all-2
---

## Goal

`sdd host <verb> ... <body-file>` reads the file with `open()` (`body_text` in `lib/sdd/ops/hosting.py`), the one file read left in `sdd.ops` outside the `Vcs` port, so its test can't run on the fake backend and lives in `test_cli.py` on real git.

## Acceptance criteria

- `body_text` reads the body through the `Vcs` it is given, keeping it byte for byte as today (no newline translation, undecodable bytes kept as `surrogateescape` does), which may need a `Vcs` read that doesn't translate newlines, pinned in `test_vcs_contract.py` on both backends.
- The body-file test runs in `test_sdd.py` on the swappable backend.

## Notes

- Found while moving `test_sdd.py` onto the backend (`sdd-swappable-test-suite`).
