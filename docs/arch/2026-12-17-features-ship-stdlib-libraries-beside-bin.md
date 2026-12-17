---
title: Features ship stdlib Python libraries beside thin CLI entrypoints
status: accepted
date: 2026-12-17
areas: [install, sdd/cli, core/secrets]
supersedes: []
amends: []
---

# Features ship stdlib Python libraries beside thin CLI entrypoints

## Intent

Allow separate installations of the workflow tools — iterating in a working tree or worktree without affecting the OS-wide installed copy — and require no extra packages or special setup to run, while letting Python tools and tests import domain logic directly instead of forking CLI subprocesses.

## Context

`sdd`, `sdd-orchestrate`, and `secrets` grew into multi-thousand-line single-file scripts mixing domain logic, CLI parsing, and output formatting. Because there was no importable library layer, `sdd-orchestrate` forked `sdd` as a subprocess dozens of times per refresh tick, and tests drove every domain edge case through thousands of Python subprocesses (taking 15–53 minutes per full `pytest` run on a 619-test pure-Python suite, with ~98% of wall time spent in Python subprocess forks).

## Decision

- Features may ship importable Python 3 standard-library packages under their `lib/` directory alongside thin CLI entrypoints in `bin/`.
- The installer renders each selected feature's `lib/` into `.rendered/lib/` using the same atomic render and name-collision rules as `bin/` and `skills/`, skipping bytecode caches.
- Each thin `bin/` entrypoint resolves `../lib` relative to its own resolved path and prepends it ahead of other import paths, so installed copies under `.rendered/bin/` always load `.rendered/lib/` regardless of ambient environment variables, while working-tree or worktree invocations load that checkout's own `lib/`.
- Package names under `lib/` must not shadow Python standard-library module names (e.g., `secrets_cli` rather than `secrets`).
- Domain modules own logic and return structured data or raise typed errors; CLI entrypoints and controllers handle argument parsing, human/JSON formatting, and exit codes.

## Alternatives considered

- **Keep single-file scripts and import them via dynamic file loaders in tests.** Leaves domain logic coupled to `argparse` and stdout printing, forces every caller to emulate CLI invocation, and leaves `sdd-orchestrate` unable to share a loaded repository snapshot across operations cleanly.
- **Install features as editable pip packages (`pip install -e`).** Breaks the principle that tools run with no extra packages or special setup and couples the OS-wide installation to whichever checkout was installed last.
- **Keep CLI subprocesses and rely only on `.pyc` caching or `pytest-xdist`.** Measured `.pyc` caching alone saves negligible time against full Python process startup, and parallelizing thousands of redundant forks still leaves `sdd-orchestrate` spawning 5–8 Python processes per refresh tick.

## Consequences

- `install.sh` manages one more per-feature directory (`lib/`), and two features shipping the same top-level package name fail the render loudly.
- Tools remain zero-dependency at runtime (stdlib Python 3 only) and can be iterated on freely in any checkout or worktree without affecting running agents on `.rendered/`.
- CLI tests narrow to testing argument binding, formatting, exit codes, and thin subprocess smoke checks, while domain and orchestration tests run in-process.
