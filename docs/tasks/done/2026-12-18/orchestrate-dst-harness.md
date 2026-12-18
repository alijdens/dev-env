---
title: Add seeded deterministic simulation tests for sdd-orchestrate and retire feature spec
areas: [sdd/orchestrate]
after: [sdd-swappable-test-suite]
arch: [2026-12-17-ports-and-dst-for-sdd-testing, 2026-11-28-a-deterministic-driver-runs-orchestration, 2026-11-25-runs-share-a-repo-through-git]
rules: []
spec: [sdd-library-and-dst]
uses: [sdd-orchestrate]
claimed: 2026-12-18T16:06:53-03:00 axel.lijdens@gmail.com 877342 run=axel-Precision-5570:orchestrate-dst-harness
---

## Goal

Add a seeded Deterministic Simulation Testing (DST) suite for `sdd.orchestrate` that exercises randomized agent completions, stalls, external branch/PR races, transient outages, and mid-flight driver crashes/restarts while asserting universal state-machine invariants, calibrate the default seed budget empirically, and delete the finished `sdd-library-and-dst` feature spec.

## Acceptance criteria

- `ai-workflow/features/sdd/tests/test_orchestrate_dst.py` implements a seeded `SimHarness(seed)` marked `@pytest.mark.fake_only` driving `Driver` over `FakeVcs`, `FakeHost`, `MemoryStore`, `Clock`, and a randomized `SimRunner`.
- The simulation injects randomized combinations of:
  - multi-task DAGs (prerequisites, `needs`, `review_areas`, `user-review`, merge policies `none`/`low`/`medium`/`high`/`all`, concurrency 1–3);
  - agent outcomes (clean PR, review findings of each severity, disputed finding, `stopped`, `taken`, `unreachable`, silent stall past `STALL_SECONDS`, malformed handback);
  - external world mutations (commits pushed to `main` causing merge conflicts, commits pushed to a PR branch after review approval, PR merged externally, CI check failures, transient and sustained `Unreachable` outages on `Vcs` and `Host`, owner answering a held question);
  - mid-flight driver crashes (`del driver`, reconstruct `Driver` from `MemoryStore` + `FakeVcs` + `FakeHost`).
- Universal invariants are asserted after every simulation step and at termination:
  1. No PR is merged with a head commit newer than its latest approved review commit, as of the run's looks at the branch: a commit pushed between two looks while the host holds the merge may land (question `held-merge-unreviewed-window`).
  2. No PR touching `review_areas`, marked `user-review`, or rated above the run's merge policy is merged automatically.
  3. Crash and reload from `MemoryStore` never drops an in-progress, held, or left PR.
  4. Transient `Unreachable` failures never drop a held or active task within `UNREACHABLE_REDOS`.
  5. Every simulated run with bounded faults reaches a valid terminal or held state (no livelock / unbounded dispatch).
- CLI options / env vars work cleanly: `--dst-seed=<N>` replays a single seed deterministically (printing the failing seed and compact event trace on assertion failure), and `--dst-seeds=<N>` / `DST_SEEDS=<N>` overrides the default seed count.
- A mutation check proves the invariant assertions catch a real broken rule (e.g., skipping the post-approval head check or dropping a held PR on reload fails the DST suite).
- Default seed count is calibrated empirically from measured per-seed timings (targeting ~1–2s in default `pytest`) and documented in a brief comment in `test_orchestrate_dst.py`, with a deeper sweep (e.g. `DST_SEEDS=500`) run during verification and any bugs uncovered either fixed or filed as `sdd` bug tasks.
- The finished feature spec `docs/specs/sdd-library-and-dst.md` is deleted (and unlinked from any remaining open records if applicable) so `sdd validate` passes with zero warnings for this feature.

## Notes

- Prerequisite `sdd-swappable-test-suite` delivers a fully in-memory `Driver` + `FakeVcs` + `FakeHost` + `MemoryStore` foundation with zero filesystem/git assumptions.
- Review `docs/specs/sdd-orchestrate.md` (linked via `uses:`) so invariants match the exact merge/hold/retake/crash rules of the orchestrator.
- Keep `SimHarness` strictly deterministic from its `random.Random(seed)` instance (no wall-clock time, no unordered set iteration, no random UUIDs outside the seeded PRNG — inject or seed session IDs if needed so replaying `--dst-seed=<N>` reproduces failures 100% identically).
- Remember `sdd validate` warns if a finished feature spec is left behind once its last task completes (`sdd/planning.md`, "Feature spec"): deleting `docs/specs/sdd-library-and-dst.md` is part of this final task's PR.
- Cite `adr: 2026-12-17-ports-and-dst-for-sdd-testing` in `test_orchestrate_dst.py`.
