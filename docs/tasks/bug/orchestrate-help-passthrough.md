---
title: sdd orchestrate --help fails with 'unrecognized arguments' instead of passing --help to sdd-orchestrate
areas: [sdd/cli]
after: []
arch: []
rules: []
---

## Goal

`sdd orchestrate --help`, which the `orchestrate` subcommand's own help points readers to, prints `sdd-orchestrate`'s help instead of failing.

## Acceptance criteria

- `sdd orchestrate --help` (and any `sdd orchestrate` call whose first pass-through argument starts with `-`) runs `sdd-orchestrate` with those arguments.
- A test in `test_cli.py` fails when the first pass-through argument is an option and doesn't reach `sdd-orchestrate`.

## Notes

- Today it prints the top-level usage and `sdd: error: unrecognized arguments: --help` (exit 2), on main before `sdd-mutating-ops-and-cleanup` too: argparse's `nargs=argparse.REMAINDER` positional doesn't take a first argument that looks like an option. `sdd orchestrate start --help` works.
