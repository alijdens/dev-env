---
title: sdd library architecture, declarative CLI layer, and deterministic simulation testing
areas: [install, core/secrets, sdd/cli, sdd/hosting, sdd/orchestrate]
arch: [2026-12-17-features-ship-stdlib-libraries-beside-bin, 2026-12-17-ports-and-dst-for-sdd-testing]
rules: []
---

# sdd library architecture, declarative CLI layer, and deterministic simulation testing

## Goal

Turn `sdd` (and `secrets`) into stdlib-only Python libraries behind thin declarative CLI controllers, move `sdd-orchestrate` to call `sdd` in-process over a single snapshot per refresh, and add domain ports (`Vcs`, `Host`, `Store`) with Deterministic Simulation Testing (DST) so the `dev-env` test suite drops from 15–53 minutes to single-digit seconds while catching orchestrator crash/interleaving bugs before production runs.

## How it works

- **Separate installations preserved:** `ai-workflow/install.sh` copies each feature's `lib/` into `.rendered/lib/` (excluding `__pycache__` and failing on cross-feature name collisions). Thin `bin/` entrypoints (`bin/sdd`, `bin/sdd-orchestrate`, `bin/secrets`) compute `../lib` from `os.path.realpath(__file__)` and insert it at `sys.path[0]`. Installed tools under `.rendered/bin/` always load `.rendered/lib/` regardless of ambient `PYTHONPATH`; working-tree/worktree runs and `pytest` load that checkout's own `lib/` without touching the OS-wide install.
- **CLI behavior unchanged:** Every existing `sdd`, `sdd orchestrate`, and `secrets` subcommand, flag, text output, `--json` payload, and exit code (`0`, `1`, `75`) works as before.
- **Library usage:** Callers (`sdd-orchestrate`, tests) import `sdd` directly, open a `Project` against a `Vcs` implementation, take one `Project.snapshot()` per refresh, and call pure `sdd.ops` functions returning typed dataclasses/dicts.
- **Testing modes:**
  - `pytest` (optionally with `-n 8` via `pytest-xdist`) runs domain and orchestrator tests against `FakeVcs`, `FakeHost`, and `MemoryStore`, runs `test_vcs_contract.py` against **both** `GitVcs` and `FakeVcs`, runs a reduced-scope real-`git` + subprocess E2E smoke suite, and runs seeded DST simulations.
  - `pytest --real-vcs` (or `SDD_TEST_VCS=git`) swaps the shared fixture to real `GitVcs` + `FileStore` across all domain and deterministic scenario tests (skipping `@pytest.mark.fake_only` randomized fault storms). pytest only accepts `--real-vcs` when the path it is given is in `ai-workflow/features/sdd` (the directory itself, `tests`, or a file in it), since the option lives in `tests/conftest.py`; from a parent path such as `ai-workflow/features`, use `SDD_TEST_VCS=git`.
  - `pytest -k test_dst --dst-seed=<N>` replays any failing DST seed deterministically in milliseconds; `DST_SEEDS=<N>` / `--dst-seeds=<N>` controls sweep depth.

## Shape

### Architecture and Layer Boundaries

```mermaid
flowchart TD
    CLI["bin/sdd (thin CLI entrypoint)"] --> REG["sdd.cli (declarative CommandSpec controller)"]
    ORCH_BIN["bin/sdd-orchestrate (thin CLI entrypoint)"] --> ORCH["sdd.orchestrate (Driver state machine)"]
    REG --> DOMAIN["sdd (Project, Snapshot, Graph, ops)"]
    ORCH --> DOMAIN
    DOMAIN --> VCS["Vcs protocol"]
    DOMAIN --> HOST["Host protocol"]
    ORCH --> VCS
    ORCH --> HOST
    ORCH --> STORE["Store protocol"]
    ORCH --> RUNNER["Runner / Clock / Notifier"]

    VCS --> GIT["GitVcs (real git + filesystem)"]
    VCS --> FAKE_VCS["FakeVcs (in-memory DST)"]
    HOST --> GH["GitHubHost (real gh CLI)"]
    HOST --> FAKE_HOST["FakeHost (in-memory DST)"]
    STORE --> FILE_STORE["FileStore (run.json + flock)"]
    STORE --> MEM_STORE["MemoryStore (JSON round-trip DST)"]
```

Orchestration behavior itself stays governed by the existing `sdd-orchestrate` component spec; this feature changes only its packaging, in-process use of `sdd`, port boundaries, and test harness.

### Package Layout

```text
ai-workflow/features/core/
  bin/secrets                  # thin entrypoint: sys.path.insert(0, ../lib), secrets_cli.main()
  lib/secrets_cli/             # named secrets_cli so ../lib never shadows stdlib secrets
  tests/test_secrets.py        # in-process tests + 3 real subprocess CLI smoke tests

ai-workflow/features/sdd/
  bin/sdd                      # thin entrypoint: sys.path.insert(0, ../lib), sdd.cli.main()
  bin/sdd-orchestrate          # thin entrypoint: sys.path.insert(0, ../lib), sdd.orchestrate_cli.main()
  lib/sdd/
    __init__.py                # public exports (Project, Snapshot, GitVcs, GitHubHost, ops, Error, Unreachable)
    errors.py                  # Error, Unreachable, EXIT_UNREACHABLE
    ports.py                   # Vcs, Host, Store protocols + GitVcs, GitHubHost, FileStore
    project.py                 # Project, RevProject, Snapshot, Task, Question, Idea, Record, Graph
    ops/                       # pure domain functions (zero argparse/print/sys.exit/implicit cwd), re-exported from sdd.ops
    cli.py                     # declarative CommandSpec registry, cached build_parser(), formatters, invoke()
    orchestrate.py             # Driver state machine calling sdd.ops over one Snapshot per refresh
    orchestrate_cli.py         # sdd-orchestrate CLI parsing and subcommands
  tests/
    conftest.py                # --real-vcs / SDD_TEST_VCS=git swappable backend fixture + fake_only marker
    fakes.py                   # FakeVcs, FakeHost, MemoryStore + fault injection hooks
    test_sdd.py                # domain tests (in-process, swappable backend)
    test_cli.py                # CLI translation layer + thin real-subprocess E2E smoke tests
    test_vcs_contract.py       # parity suite parametrized over [GitVcs, FakeVcs]
    test_fakes.py              # FakeHost on both backends, MemoryStore beside FileStore, outages, the backend switch
    test_orchestrate.py        # deterministic orchestrator scenarios (swappable backend)
    test_orchestrate_dst.py    # seeded randomized DST harness + universal invariants
```

### Ports (`sdd.ports`)

- **`Vcs`**: Repo-scoped protocol with `for_path(path) -> Vcs` for secondary paths (separate data repo, worktrees, throwaway clones, tooling repo). Covers file access (`exists`, `lexists`, `is_file`, `is_dir`, `read_file(relpath, rev=None)` raising `FileNotFoundError`, `read_bytes`, `file_size`, `list_files(*prefixes, rev=None, hidden=True)`, `write_file`, `copy_file`, `move_file`, `remove_file`, `make_dir`, `batch_read_blobs(rev, paths)` leaving out paths the commit lacks), repo/ref queries (`toplevel`, `git_common_dir`, `git_path`, `local_config`, `set_local_config`, `config_get`, `remote_url`, `remote_head`, `symbolic_ref`, `rev_parse`, `cat_file_exists`, `merge_base_is_ancestor`, `rev_list`, `rev_list_count`, `parents`, `log`, `diff_numstat`, `diff_names`, `diff_quiet`, `check_attr`, `grep`, `status_porcelain`, `changed_files`, `ls_remote`, `for_each_ref`), and mutations (`fetch`, `push` with `--force-with-lease`, `delete_remote_branch`, `worktree_add`, `worktree_remove`, `worktree_list`, `worktree_prune`, `branch_delete`, `branch_force`, `checkout_paths`, `switch_create`, `reset_hard`, `clean`, `merge_ff_only`, `merge_squash`, `merge_tree` returning `(tree_sha, conflict_paths)`, `commit_all`, `mktree`, `commit_tree`, `hash_object`, `rm_cached`, `update_ref`).
  - `GitVcs` executes real `git` + filesystem I/O. In test fixtures, fast/isolated git config is passed via **environment variables** (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>`/`GIT_CONFIG_VALUE_<n>` setting `gc.auto=0` and `core.fsync=none`, and `GIT_AUTHOR_*`/`GIT_COMMITTER_*` for the identity) — never prepending `-c` CLI args, which would shift `$1` in git wrapper tests.
  - `FakeVcs` models commits, branches, bare remotes, refs, worktrees, `.gitignore`/`.gitattributes`, and file trees in Python dicts, enforcing real git's ref-namespace prefix rule (e.g. `refs/sdd/resume/a/q` blocks `refs/sdd/resume/a`) and supporting deterministic `Unreachable` fault injection on `fetch`/`push`/`ls_remote`.
- **`Host`**: `pr_find(branch) -> list[int]`, `pr_create(base, head, title, body) -> str` (the PR's URL), `pr_body(pr) -> str`, `pr_state(pr) -> str` (normalized domain states: `merged`, `closed`, `conflict`, `failed <names>`, `behind`, `waiting`, `open`), `pr_merge(pr, head=None) -> None`, `pr_cancel_merge(pr) -> None`, `pr_ready(pr) -> None`, `pr_approve(pr) -> None`, `comment_list(pr) -> list[dict]`, `comment_post(pr, body) -> int`, `comment_get(pr, comment_id) -> dict`.
  - `GitHubHost` wraps `gh` CLI (preserving existing network/merge retry counts and `sdd-host:` validation).
  - `FakeHost` operates exclusively through the active `Vcs` protocol (never touching `FakeVcs` internals) so it works identically with `FakeVcs` by default and with `GitVcs` under `--real-vcs`, with per-verb `Unreachable` fault injection.
- **`Store`**: Multi-file per-run store protocol matching `sdd-orchestrate`'s real persistence surface: `dir` / `name`, `locked()`, `read(name, default=None)`, `write(name, data)`, `read_text(name)` / `write_text(name, text)`, `remove(name)`, `drop()` (a failed start leaves no run behind), `mtime(name)`, `control()`, `update_control(fn)`, `agent_log_path(name)` / `agent_log_size(path)` (the path `agent_log_path` returned), `sibling_runs()` (for `run_states`, `run_having`, `newest_record`, `lock_left`) and `runs()`.
  - **`Runs`**: the repo's runs under one base (`base`, `store(name)`, `names()`, `states()`, `entries()`), which `sdd-orchestrate`'s commands pick, name and list runs through; `orchestrate_cli.PORTS` is where the commands get their `Vcs`, `Runs`, `Host` and `Driver`, so tests hand them fakes.
  - `FileStore` / `FileRuns` back runs on disk under `<git-common-dir>/sdd-orchestrate/<run>/` with `fcntl.flock`; `MemoryStore` / `MemoryRuns` live in a shared in-memory `RunsRegistry` and JSON-round-trip every `read()`/`write()` so serialization bugs fail immediately.

### Declarative CLI Controller (`sdd.cli`)

Stdlib-only (`dataclasses`, `inspect`, `argparse`, `typing`):

```python
@dataclass(frozen=True)
class ArgSpec:
    flags: tuple[str, ...]
    param: str
    help: str = ""
    default: Any = None           # immutable only (None / tuple, never mutable [])
    action: str | None = None     # "store_true", "append", "extend", etc.
    nargs: int | str | None = None
    const: Any = None             # e.g. CLEAR sentinel for `set --user-review`
    dest: str | None = None       # e.g. --as -> as_, --for -> target
    metavar: str | None = None
    type: Callable[[str], Any] | None = None
    required: bool = False
    choices: tuple[str, ...] | None = None
    mutex_group: str | None = None

@dataclass(frozen=True)
class CommandSpec:
    name: str
    fn: Callable[..., Any]        # pure function in sdd.ops (avoiding Python builtins: review_round, set_fields)
    args: tuple[ArgSpec, ...]
    format_text: Callable[[Any, TextIO, TextIO], None]
    help: str = ""
    json_help: str | None = None  # non-None enables --json with command-specific help text
    fixed_kwargs: tuple[tuple[str, Any], ...] = ()  # e.g. adr/rule sharing record op
    allows_main: bool | Callable[[argparse.Namespace], bool] = False  # e.g. doc allows --main except `doc new`
    add_help: bool = True         # False for `orchestrate` pass-through
    exit_code: Callable[[Any], int] | None = None  # for non-exception exit 1 (validate, stale, doc check)
    main_files: Callable[[Project], Any] | None = None  # `--main` without a worktree (blockers: RevProject)
    main_flag: bool = False       # also takes `--main` after the command name (blockers)
    env_kwargs: tuple[tuple[str, str], ...] = ()  # (param, env var) read at the CLI boundary, e.g. start's run_id from SDD_RUN
```

`build_parser()` builds and caches `ArgumentParser` once per process (with `default=argparse.SUPPRESS` on subparser `--main` overrides like `blockers --main` so root `--main` isn't clobbered). `dispatch()` normalizes sequence args into fresh lists, passes the function's context parameters by name (`proj`, `snapshot`, `vcs`, `code_repo`, `host`, `data_host` (the host of the data's repo, which a separate data repo makes differ from the code's), `data_dir`, and `in_process` for the CLI-only `orchestrate` pass-through; the project, the repo and the hosts are made on first use, so a command only reaches them on the paths that need them), invokes `spec.fn(...)`, writes the result's `warnings` to `err` (including when `--json` is set, e.g. `ready`), renders `--json` (the result's `json()` when it has one) or `format_text`, and maps `Unreachable` → exit `75` and `Error` → exit `1`. Mutating ops return an `Outcome` (notes, warnings, the path written, the PR opened); one that fails partway (a claim PR opened, then its merge refused) raises an `Error` carrying the notes so far, which the CLI prints before the error. `test_cli.py` checks every `ArgSpec.param` + `fixed_kwargs` + `env_kwargs` against `inspect.signature(spec.fn)`, and statically that nothing under `sdd.ops` or `sdd.project` imports `argparse` or uses `print`, `sys.exit`, `os.getcwd` or `sys.argv`.

### Deterministic Simulation Testing (`test_orchestrate_dst.py`)

```mermaid
sequenceDiagram
    participant Sim as SimHarness (seeded PRNG)
    participant Drv as Driver (sdd.orchestrate)
    participant VCS as FakeVcs + Faults
    participant Host as FakeHost + Faults
    participant Inv as InvariantChecker

    Sim->>Drv: step() / advance clock
    Drv->>VCS: fetch / Project.snapshot()
    alt injected outage
        VCS-->>Drv: Unreachable
    else normal
        VCS-->>Drv: updated refs + docs
    end
    Drv->>Host: pr_state / comment_list / pr_merge
    Sim->>Sim: random world event (agent finishes/stalls, main advances, conflict, question answered, driver crash + reload from MemoryStore)
    Sim->>Inv: check_all(Drv, VCS, Host, Store)
```

Universal invariants checked after every step and at termination:
1. No PR merges with a head commit newer than its latest approved review commit.
2. No PR touching `review_areas`, marked `user-review`, or rated above the merge policy merges automatically.
3. Mid-flight driver crash and reload from `MemoryStore` never drops an in-progress, held, or left PR.
4. Transient `Unreachable` failures never drop a held or active task within `UNREACHABLE_REDOS`.
5. Every simulated run with bounded faults reaches a valid terminal or held state (no livelock).

The default seed budget in `pytest` is calibrated empirically in the final task once real per-seed timings are measured (targeting ~1–2s by default, with `DST_SEEDS` / `--dst-seeds` for deeper sweeps).
