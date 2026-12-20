"""The fakes' own behavior beyond the `Vcs` contract (adr: 2026-12-17-ports-and-dst-for-sdd-testing): `FakeHost` on both
backends, `MemoryStore` next to `FileStore`, the outages they inject, and the conftest switch between backends."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import fakes
from sdd.errors import Error, Unreachable
from sdd.ports import FileStore, Host, Store, Vcs, VcsError

TESTS = Path(__file__).resolve().parent


@pytest.fixture(params=["git", "fake"])
def b(request, make_backend):
    return make_backend(request.param)


def test_the_fakes_implement_the_ports(make_backend):
    vcs, host, store = make_backend("fake")()
    assert isinstance(vcs, Vcs) and isinstance(host, Host) and isinstance(store("/runs/a"), Store)
    for port, fake in ((Vcs, fakes.FakeVcs), (Host, fakes.FakeHost), (Store, fakes.MemoryStore)):
        missing = {name for name in vars(port) if not name.startswith("_") and callable(getattr(port, name))} - set(dir(fake))
        assert not missing, f"{fake.__name__} lacks {missing}"


# --- FakeHost -------------------------------------------------------------------------------


def pr_branch(vcs, name, files):
    vcs.switch_create(name, "origin/main")
    for path, text in files.items():
        vcs.write_file(path, text)
    vcs.commit_all(f"work on {name}", ".")
    vcs.push("origin", f"HEAD:refs/heads/{name}")
    return vcs.rev_parse("HEAD")


def test_host_squash_merges_a_pr_into_the_remote(b):
    vcs, host, _ = b()
    base = vcs.rev_parse("HEAD")
    head = pr_branch(vcs, "topic", {"t.txt": "t\n"})
    url = host.pr_create("main", "topic", "Add t", "The body.")
    number = int(url.rsplit("/", 1)[1])
    assert host.pr_find("topic") == [number] and host.pr_body(number) == "The body." and host.pr_state(url) == "open"
    for wrong in (lambda: host.pr_create("main", "topic", "Again", ""), lambda: host.pr_create("main", "nope", "No branch", ""),
                  lambda: host.pr_merge(number, head=base), lambda: host.pr_state(99)):
        with pytest.raises(Error):
            wrong()
    host.pr_merge(number, head=head)
    assert host.pr_state(number) == "merged" and host.pr_find("topic") == []
    vcs.fetch("origin")
    main = vcs.rev_parse("origin/main")
    assert vcs.parents(main) == [base] and vcs.log(main, fmt="%s", limit=1) == ["Add t (#1)"]
    assert vcs.read_file("t.txt", rev=main) == "t\n" and host.remote.worktree_list() == [(host.remote.path, None)]
    with pytest.raises(Error):
        host.pr_merge(number)


def test_host_states_conflicts_failed_checks_and_waiting_merges(b):
    vcs, host, _ = b({"f": "1\n"})
    pr_branch(vcs, "a", {"f": "a\n"})
    pr_branch(vcs, "b", {"f": "b\n"})
    pr_branch(vcs, "c", {"c": "c\n"})
    a, bee, c = (int(host.pr_create("main", n, n, "").rsplit("/", 1)[1]) for n in "abc")
    host.pr_merge(a)
    assert host.pr_state(bee) == "conflict"
    with pytest.raises(Error):
        host.pr_merge(bee)
    host.check(c, "lint", "failure")
    host.check(c, "tests", "failure")
    assert host.pr_state(c) == "failed lint, tests"
    host.check(c, "lint", "pending")
    host.check(c, "tests", "success")
    with pytest.raises(Error):
        host.pr_merge(c)  # a check still running holds a merge that isn't automatic
    host.auto_merge = True
    host.pr_merge(c)
    assert host.pr_state(c) == "waiting" and host.settle() == []
    host.pr_cancel_merge(c)
    assert host.pr_state(c) == "open"
    host.pr_merge(c)
    host.check(c, "lint", "success")
    host.hold(c)
    assert host.settle() == []
    host.hold(c, False)
    assert host.settle() == [c] and host.pr_state(c) == "merged"


def test_host_tells_a_pr_behind_its_base_and_one_whose_branch_is_gone(b):
    vcs, host, _ = b()
    host.up_to_date = True
    pr_branch(vcs, "x", {"x": "x\n"})
    pr_branch(vcs, "y", {"y": "y\n"})
    x, y = (int(host.pr_create("main", n, n, "").rsplit("/", 1)[1]) for n in "xy")
    host.pr_merge(x)
    assert host.pr_state(y) == "behind"
    vcs.push("origin", ":refs/heads/y")
    assert host.pr_state(y) == "closed" and host.pr_find("y") == []
    assert host.pr_find("y", "unmerged") == [y] and host.pr_find("x", "unmerged") == []  # x is merged
    with pytest.raises(Error):
        host.pr_find("y", "closed")


def test_host_comments_approvals_and_ready(make_backend):
    vcs, host, _ = make_backend("fake")()
    head = pr_branch(vcs, "c", {"c": "c\n"})
    number = int(host.pr_create("main", "c", "C", "").rsplit("/", 1)[1])
    first = host.comment_post(number, "<!-- sdd-review pr=1 round=1 -->")
    second = host.comment_post(number, "second")
    assert host.comment_list(number) == [{"id": first, "body": "<!-- sdd-review pr=1 round=1 -->"}, {"id": second, "body": "second"}]
    assert host.comment_get(number, second) == {"id": second, "body": "second"}
    with pytest.raises(Error):
        host.comment_get(number, 1)
    host.pr_approve(number)
    host.pr_ready(number)
    assert host.prs[number]["approvals"] == [head] and not host.prs[number]["draft"]


def test_host_outages_are_retried_like_gh_and_then_unreachable(make_backend):
    vcs, host, _ = make_backend("fake")()
    pr_branch(vcs, "c", {"c": "c\n"})
    host.outage("pr_create", 2)  # within GitHubHost's retries (SDD_RETRY_SECONDS=0,0: three tries)
    number = int(host.pr_create("main", "c", "C", "").rsplit("/", 1)[1])
    assert host.calls == ["pr_create"] * 3
    host.outage("pr_state")
    with pytest.raises(Unreachable):
        host.pr_state(number)
    host.restore("pr_state")
    assert host.pr_state(number) == "open"


# --- FakeVcs outages ---------------------------------------------------------------------------


def test_vcs_outages_pass_within_the_retries_and_are_unreachable_beyond(make_backend):
    vcs, _, _ = make_backend("fake")()
    world = vcs.world
    world.attempts.clear()
    world.outage("fetch", 2)
    vcs.fetch("origin")
    assert world.attempts == ["fetch"] * 3
    world.outage("fetch", 3)
    with pytest.raises(Unreachable):
        vcs.fetch("origin")
    world.outage("push", 1)
    with pytest.raises(VcsError) as failed:
        vcs.push("origin", "HEAD:refs/heads/x", retry=False)
    assert not isinstance(failed.value, Unreachable)  # one try, whose failure is a plain one whatever its cause
    world.outage("ls_remote")
    with pytest.raises(Unreachable):
        vcs.ls_remote("origin")
    assert vcs.remote_head("origin") is None
    world.outage("push")
    vcs.delete_remote_branch("origin", "main")  # best effort: an outage is no failure
    world.restore()
    assert vcs.ls_remote("origin", "main") == [(vcs.rev_parse("HEAD"), "refs/heads/main")]


# --- MemoryStore ------------------------------------------------------------------------------


@pytest.fixture(params=["file", "memory"])
def stores(request, tmp_path):
    """Makes a run's store from its directory, and moves a file's mtime past every other's."""
    registry = fakes.RunsRegistry()

    def make(name):
        path = str(tmp_path / "runs" / name) if name else str(tmp_path / "runs")
        return FileStore(path) if request.param == "file" else fakes.MemoryStore(registry, path)

    def later(store, name):
        if request.param == "file":
            stamp = max(os.path.getmtime(os.path.join(store.dir, name)), *(os.path.getmtime(p) for p in (tmp_path / "runs").glob("*/run.json"))) + 10
            os.utime(os.path.join(store.dir, name), (stamp, stamp))
        else:
            store.write_text(name, store.read_text(name))

    make.later = later
    make.kind = request.param
    return make


def test_store_files_round_trip_through_json(stores):
    store = stores("a")
    assert store.name == "a" and store.read("run.json") is None and store.read("run.json", {}) == {} and store.mtime("run.json") is None
    store.write("run.json", {"tasks": ("x", "y"), 1: None})
    assert store.read("run.json") == {"tasks": ["x", "y"], "1": None}  # as a file gives it back
    assert store.mtime("run.json") is not None
    with pytest.raises(TypeError):
        store.write("status.json", {"bad": object()})
    store.write_text("report.md", "# Report\n")
    assert store.read_text("report.md") == "# Report\n" and store.read_text("missing.md") is None
    assert store.control() == {}
    store.update_control(lambda data: data.update(stop=True))
    assert store.control() == {"stop": True}
    log = store.agent_log_path("worker-x.log")
    assert log == os.path.join(store.dir, "agents", "worker-x.log") and store.agent_log_size(log) is None
    if stores.kind == "file":
        Path(log).write_text("héllo")
    else:
        store.append_agent_log(log, "héllo")
    assert store.agent_log_size(log) == 6


def test_store_sees_its_sibling_runs_the_latest_last(stores):
    legacy, a, b = stores(None), stores("a"), stores("b")
    a.write("run.json", {"run": "a"})
    b.write("run.json", {"run": "b"})
    stores.later(a, "run.json")
    assert [name for name, _ in b.sibling_runs()] == ["b", "a"]
    legacy.write("run.json", {"run": "before names"})
    assert a.sibling_runs()[0] == (None, {"run": "before names"})


def test_runs_name_store_and_list_their_base_and_a_store_removes_a_file_or_drops_its_run(stores):
    legacy, a, b = stores(None), stores("a"), stores("b")
    for store in (legacy, a, b):
        store.write("run.json", {"run": store.name})
    stores.later(a, "run.json")
    runs = b.runs()
    assert runs.base == legacy.dir and runs.names() == ["b", "a"] and runs.states()[0] == (None, {"run": "runs"})
    assert runs.entries() == [("a", True), ("agents", True), ("b", True), ("run.json", False)]
    assert runs.store("a").read("run.json") == {"run": "a"} and runs.store(None).dir == legacy.dir
    a.write_text("report.md", "# Report\n")
    a.remove("report.md")
    a.remove("report.md")
    assert a.read_text("report.md") is None and a.read("run.json") == {"run": "a"}
    a.drop()
    assert runs.names() == ["b"] and ("a", True) not in runs.entries()


def test_memory_store_lock_is_not_reentrant(make_backend):
    store = fakes.MemoryStore(fakes.RunsRegistry(), "/runs/a")
    with store.locked(), pytest.raises(RuntimeError):
        store.control()


# --- the backend switch -----------------------------------------------------------------------


def test_git_backend_configures_git_through_the_environment(make_backend):
    make_backend("git")
    get = lambda key: subprocess.run(["git", "config", key], capture_output=True, text=True).stdout.strip()  # noqa: E731
    assert (get("gc.auto"), get("core.fsync"), os.environ["GIT_CONFIG_COUNT"]) == ("0", "none", "2")


def test_real_vcs_switches_the_backend_and_skips_fake_only_tests(tmp_path):
    (tmp_path / "conftest.py").write_text((TESTS / "conftest.py").read_text())
    (tmp_path / "test_probe.py").write_text(textwrap.dedent("""\
        import pytest

        def test_kind(backend):
            vcs, host, store = backend()
            print("KIND", backend.kind, type(vcs).__name__, type(store(backend.root + "/runs/a")).__name__)

        @pytest.mark.fake_only
        def test_storm():
            pass
        """))
    env = {k: v for k, v in os.environ.items() if k != "SDD_TEST_VCS"}
    env["PYTHONPATH"] = os.pathsep.join([str(TESTS), str(TESTS.parent / "lib")])

    def run(*args, **extra):
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", str(tmp_path), *args],
                              env={**env, **extra}, cwd=tmp_path, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout

    assert "KIND fake FakeVcs MemoryStore" in (out := run()) and "2 passed" in out
    for out in (run("--real-vcs"), run(SDD_TEST_VCS="git")):
        assert "KIND git GitVcs FileStore" in out and "1 passed, 1 skipped" in out
