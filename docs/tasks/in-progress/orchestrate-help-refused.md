---
title: sdd orchestrate --help fails with unrecognized arguments
areas: [sdd/cli]
after: []
arch: []
rules: []
claimed: 2026-12-20T14:22:46-03:00 axel.lijdens@gmail.com eef942 run=axel-Precision-5570:all-2
---

## Goal

`sdd orchestrate --help`, which `sdd --help` points to for the driver's commands, prints the driver's help instead of failing.

## Acceptance criteria

- `sdd orchestrate --help` and `sdd orchestrate -h` print `sdd-orchestrate`'s help and exit 0, run as the executable and through `invoke`.
- Arguments after `orchestrate` that start with `-` reach `sdd-orchestrate` unchanged (`sdd orchestrate --help`, `sdd orchestrate -- x`).

## Notes

The `orchestrate` subparser takes the rest as `nargs=argparse.REMAINDER`, and on Python 3.11 argparse refuses a REMAINDER whose first argument looks like an option: `sdd orchestrate --help` exits 2 with `sdd: error: unrecognized arguments: --help`. `sdd orchestrate status --help` works. Found while moving the CLI into `lib/sdd` (sdd-lib-and-ports); the old single-file `bin/sdd` fails the same way.
