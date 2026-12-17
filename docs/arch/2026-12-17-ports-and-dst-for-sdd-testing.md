---
title: Domain ports and deterministic simulation test sdd without subprocesses
status: accepted
date: 2026-12-17
areas: [sdd/cli, sdd/hosting, sdd/orchestrate]
supersedes: []
amends: []
---

# Domain ports and deterministic simulation test sdd without subprocesses

## Intent

Keep `sdd` and `sdd-orchestrate` tests fast (single-digit seconds by default), catch state-machine crash-recovery and interleaving bugs before production runs hit them, and retain an easy way to verify the same unit and scenario suite against real `git`.

## Context

Orchestrated runs repeatedly surfaced state-machine, crash-restart, and race-condition bugs (dropped holds on transient errors, forgotten PRs on restart, blocked runs exiting early). Testing `sdd-orchestrate` exclusively through real `git` repos and subprocesses made every scenario slow and made randomized interleaving/fault-injection testing impractical. Conversely, mocking low-level POSIX filesystem calls adds complexity for negligible speed gain while hiding real `git` quirks such as ref-namespace prefix collisions and merge-tree behavior.

## Decision

- Isolate external boundaries behind narrow domain-level protocols — version control (`Vcs`), PR hosting (`Host`), persistent run state (`Store`), plus the existing `Runner`, `Clock`, and `Notifier` — rather than mocking raw filesystem calls.
- Domain and orchestration tests default to fast in-memory implementations (`FakeVcs`, `FakeHost`, `MemoryStore`) via a shared test fixture, while supporting a single test-runner switch (`--real-vcs` or an environment variable) that runs the same unit and scenario suite against real `git` and file-backed storage without changing tests (skipping only fake-only fault-injection tests).
- A mandatory adapter contract suite always runs against both the real `git` adapter and the in-memory fake on every test run, alongside a small real-`git` and real-CLI end-to-end smoke suite, so the fake cannot silently drift from real `git` semantics.
- `sdd-orchestrate` carries a seeded Deterministic Simulation Testing (DST) suite that injects randomized agent completions, stalls, external branch/PR changes, transient outages, and mid-flight driver crashes/restarts while asserting state-machine invariants after every step.

## Alternatives considered

- **Run every test against real `git` repos in `tmp_path`.** Even after removing Python subprocess forks, ~25,000 real `git` invocations across the suite keep tests slow and make running hundreds of randomized interleavings impractical.
- **Mock low-level POSIX calls (`open`, `os.walk`, `subprocess`).** High maintenance cost, brittle coupling to implementation details, and negligible benefit over domain ports since local temp-file I/O is microseconds.
- **Test only against in-memory fakes with no real-`git` parity mechanism.** Risks silent divergence on real `git` edge cases (ref-namespace collisions, worktree state, squash merges, separate data repos).

## Consequences

- New `Vcs` operations must be implemented in both the real `git` adapter and the in-memory fake and pinned by the shared contract suite.
- Day-to-day test runs complete in seconds and exercise hundreds of crash/fault interleavings deterministically by seed; periodic full verification against real `git` is one command.
