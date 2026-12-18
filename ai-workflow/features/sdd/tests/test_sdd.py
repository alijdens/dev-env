"""Drives the `sdd` CLI against throwaway git repos and bare remotes.

The CLI is the lowest layer here, so these tests cover its behavior in detail, in process through
`sdd.cli.invoke()`; a few at the end run the real executable. Every PR-opening command runs with
`--no-pr`, and the commands that read a PR's comments reach a fake `gh` (the `gh` fixture, on PATH
in every test) instead of GitHub.
"""
import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections import namedtuple
from pathlib import Path

import pytest

FEATURE = Path(__file__).resolve().parents[1]
TASKS = FEATURE / "bin" / "sdd"
LIB = FEATURE / "lib"
sys.path.insert(0, str(LIB))

import sdd  # noqa: E402
import sdd.cli  # noqa: E402
import sdd.ops  # noqa: E402
import sdd.project  # noqa: E402

FAKE_GH = """\
#!/usr/bin/env python3
import json, os, sys
path, args = os.environ["FAKE_GH_STATE"], sys.argv[1:]
with open(path) as f:
    state = json.load(f)
state["calls"].append(args)
with open(path, "w") as f:
    json.dump(state, f)
if state["offline"]:
    sys.exit("gh: none of the git remotes point to a GitHub host")
down = state["down"].get(" ".join(args[:2]))
if down:
    state["down"][" ".join(args[:2])] = down - 1 if down > 0 else down
    with open(path, "w") as f:
        json.dump(state, f)
    sys.exit("error connecting to api.github.com\\ncheck your internet connection or https://githubstatus.com")
if args[:2] == ["pr", "create"]:
    head, body = args[args.index("--head") + 1], open(args[args.index("--body-file") + 1]).read()
    state["prs"].setdefault(head, []).append([9, body])
    with open(path, "w") as f:
        json.dump(state, f)
    print("https://github.com/o/r/pull/9")
elif args[:2] == ["pr", "list"]:
    print(json.dumps([{"number": n, "body": b} for n, b in state["prs"].get(args[args.index("--head") + 1], [])]))
elif args[:2] == ["pr", "view"] and args[3:] == ["--json", "body", "--jq", ".body"]:
    print(next((b for prs in state["prs"].values() for n, b in prs if str(n) == args[2]), None) or sys.exit(f"no pull requests found for {args[2]}"))
elif args[:2] == ["pr", "view"]:
    print(json.dumps(state["views"].get(args[2], {"state": "MERGED"})))
elif args[:2] == ["pr", "merge"]:
    if state.get("refuse"):
        state["refuse"] -= 1
        with open(path, "w") as f:
            json.dump(state, f)
        sys.exit("X Pull request is not mergeable")
elif args[0] == "api" and "--paginate" in args:
    comments = state["comments"].get(args[-1].split("/")[-2], [])
    for i in range(0, max(len(comments), 1), 2):  # one array per page, as `gh api --paginate` prints them
        print(json.dumps(comments[i:i + 2]))
else:
    sys.exit(f"fake gh: unexpected {args}")
"""


class FakeGh:
    """The PRs and comments the fake `gh` serves, and the calls it got."""

    def __init__(self, path):
        self.path = path
        self.save({"offline": True, "prs": {}, "comments": {}, "calls": [], "next_id": 1001, "views": {}, "down": {}})

    def online(self):
        state = self.load()
        state["offline"] = False
        self.save(state)

    def down(self, command, times):
        """`gh <command>` (e.g. "pr merge") fails on the network the next `times` times, every time with -1."""
        state = self.load()
        state["down"][command] = times
        self.save(state)

    def view(self, number, data):
        state = self.load()
        state["views"][str(number)] = data
        self.save(state)

    def clear_calls(self):
        state = self.load()
        state["calls"] = []
        self.save(state)

    def load(self):
        return json.loads(self.path.read_text())

    def save(self, state):
        self.path.write_text(json.dumps(state))

    def pr(self, head, number=7, body="Implements the task."):
        state = self.load()
        state["offline"] = False
        state["prs"].setdefault(head, []).append([number, body])
        self.save(state)
        return number

    def comment(self, number, body):
        state = self.load()
        cid, state["next_id"] = state["next_id"], state["next_id"] + 1
        state["comments"].setdefault(str(number), []).append({"id": cid, "body": body})
        self.save(state)
        return cid

    def review(self, number, rnd, commit, findings="0/0/0/0", text="The review.", risk=None, areas=None):
        rated = (f" risk={risk}" if risk else "") + ("" if areas is None else f" areas={areas}")
        return self.comment(number, f"<!-- sdd-review pr={number} round={rnd} commit={commit} findings={findings}{rated} -->\n\n{text}")

    def decisions(self, number, rnd, review, commit, text="The decisions.", unfixed=None):
        counted = "" if unfixed is None else f" unfixed={unfixed}"
        return self.comment(number, f"<!-- sdd-decisions pr={number} round={rnd} review={review} commit={commit}{counted} -->\n\n{text}")

    def clear_comments(self):
        state = self.load()
        state["comments"] = {}
        self.save(state)

    def calls(self):
        return self.load()["calls"]


FAKE_GH_CODE = compile(FAKE_GH, "gh", "exec")
SPAWN = subprocess.run


def spawn(command, *args, **kwargs):
    """`subprocess.run`, except that the fake `gh`, when it is the one on PATH, runs in this process: starting Python
    for each of the few hundred `gh` calls would take most of the suite's time."""
    script = os.path.join(os.path.dirname(os.environ["FAKE_GH_STATE"]), "ghbin", "gh")
    if command[0] != "gh" or shutil.which("gh") != script:
        return SPAWN(command, *args, **kwargs)
    out, err, argv, code = io.StringIO(), io.StringIO(), sys.argv, 0
    sys.argv = [script, *command[1:]]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(FAKE_GH_CODE, {"__name__": "__main__"})
    except SystemExit as e:
        code = 0 if e.code is None else 1
        err.write(f"{e.code}\n" if code else "")
    finally:
        sys.argv = argv
    return subprocess.CompletedProcess(command, code, out.getvalue(), err.getvalue())


@pytest.fixture(autouse=True)
def gh(tmp_path, monkeypatch):
    """A `gh` on PATH for every test: offline until a test gives it a PR, so no test reaches the real one."""
    bin_dir = tmp_path / "ghbin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(FAKE_GH.replace("#!/usr/bin/env python3", f"#!{sys.executable} -IS", 1))  # starts several times faster
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(tmp_path / "gh-state.json"))
    monkeypatch.setenv("SDD_RETRY_SECONDS", "0,0")
    monkeypatch.setattr(sdd.ports.subprocess, "run", spawn)
    return FakeGh(tmp_path / "gh-state.json")


@pytest.fixture(autouse=True)
def git_config(monkeypatch):
    """Git without the machine's configuration, and without the work that only protects real repos. In the environment,
    not as `-c` arguments, which would move the subcommand the tests' `git` wrappers look at."""
    set_git_config(monkeypatch)


def set_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    settings = {"gc.auto": "0", "core.fsync": "none", "user.email": "dev@example.com", "user.name": "Dev"}
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(settings)))
    for i, (key, value) in enumerate(settings.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)


def run(*args, cwd, check=True):
    r = sdd.cli.invoke([*map(str, args)], cwd=cwd)
    if check and r.returncode != 0:
        raise AssertionError(f"sdd {' '.join(map(str, args))} failed:\n{r.stdout}{r.stderr}")
    return r


def fails(*args, cwd):
    r = run(*args, cwd=cwd, check=False)
    assert r.returncode != 0, f"expected failure, got:\n{r.stdout}"
    return r.stderr


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def init_repo(path, branch="main"):
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", branch, cwd=path)
    return path


def commit_all(repo, message="update"):
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", message, cwd=repo)


def add_remote(repo, bare, branch="main"):
    """A bare remote reached through `git remote add`, which unlike a clone leaves origin/HEAD unset."""
    bare.mkdir(parents=True)
    git("init", "-q", "--bare", "-b", branch, cwd=bare)
    git("remote", "add", "origin", str(bare), cwd=repo)
    git("push", "-q", "-u", "origin", branch, cwd=repo)


def remote_branches(bare):
    return set(git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=bare).split())


def states(repo):
    return {line.split("\t")[0]: line.split("\t")[1] for line in run("list", cwd=repo).stdout.splitlines()}


@pytest.fixture(scope="session")
def initialized_repo(tmp_path_factory):
    """What `repo` copies: setting one up runs several git commands, and almost every test needs one."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        set_git_config(monkeypatch)
        repo = init_repo(tmp_path_factory.mktemp("initialized") / "repo")
        shutil.rmtree(repo / ".git/hooks", ignore_errors=True)  # samples
        run("init", cwd=repo)
        commit_all(repo, "set up task workflow")
    return repo


@pytest.fixture
def repo(tmp_path, initialized_repo):
    return Path(shutil.copytree(initialized_repo, tmp_path / "repo"))


@pytest.fixture
def shared(repo, tmp_path):
    """A shared-mode repo with tasks a -> b on a bare remote, and the CLI pointed at that remote."""
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    commit_all(repo, "plan")
    add_remote(repo, tmp_path / "remote.git")
    return repo


# --- setup ---------------------------------------------------------------------------------


def test_init_creates_layout_and_agent_section(repo):
    for d in ("todo", "in-progress", "tech-debt"):
        assert (repo / "docs/tasks" / d / ".gitkeep").is_file()
    assert (repo / "docs/arch").is_dir()
    content = (repo / "AGENTS.md").read_text()
    assert "sdd: docs" in content
    assert "<!-- sdd:start -->" in content
    assert run("root", cwd=repo).stdout == f"{repo / 'docs'}\nmode: shared\n"

    run("init", cwd=repo)  # re-running rewrites the section instead of appending a second one
    assert (repo / "AGENTS.md").read_text().count("sdd:start") == 1


def test_init_agent_file_is_chosen_once(tmp_path):
    repo = init_repo(tmp_path / "r")
    out = run("init", "--agent-file", "CLAUDE.md", cwd=repo).stdout
    assert "sdd: docs" in (repo / "CLAUDE.md").read_text()
    assert not (repo / "AGENTS.md").exists()
    assert "note:" not in out
    assert "already lives in CLAUDE.md" in fails("init", "--agent-file", "AGENTS.md", cwd=repo)


def test_init_without_claude_md_warns_about_claude_code(tmp_path):
    repo = init_repo(tmp_path / "r")
    assert "Claude Code only loads CLAUDE.md" in run("init", cwd=repo).stdout


def test_local_mode_wins_over_marker_and_stays_out_of_the_repo(repo, tmp_path):
    data = tmp_path / "localdata"
    run("init", "--local", data, cwd=repo)
    assert run("root", cwd=repo).stdout == f"{data}\nmode: local\n"
    assert (data / "tasks/todo/.gitkeep").is_file()
    assert git("status", "--porcelain", "--", "docs", cwd=repo) == ""


def test_root_fails_when_not_set_up(tmp_path):
    repo = init_repo(tmp_path / "r")
    assert "not initialized" in fails("root", cwd=repo)


# --- tasks, dependencies and ADRs ----------------------------------------------------------


def test_new_list_show_and_ready_follow_dependencies(repo):
    run("adr", "store", "--title", "Store", cwd=repo)
    adr = next((repo / "docs/arch").glob("*-store.md")).stem
    run("accept", adr, cwd=repo)
    assert "already exists" in fails("adr", "store", "--title", "Again", cwd=repo)
    run("new", "a", "--title", "[WIP] fix [x]", "--arch", adr, cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    run("new", "td", "--title", "Debt", "--tech-debt", cwd=repo)

    assert "[WIP] fix [x]" in run("list", cwd=repo).stdout  # brackets in a title are not a list
    assert states(repo) == {"a": "todo", "b": "todo", "td": "tech-debt"}
    assert set(run("ready", cwd=repo).stdout.split("\n")[:-1]) == {"a\ttodo\t[WIP] fix [x]\t1\t\t\t", "td\ttech-debt\tDebt\t0\t\t\t"}
    show = run("show", "b", cwd=repo).stdout
    assert "prereqs:\n  a\ttodo" in show and "ready: no, waiting on a" in show
    assert str(repo / "docs/arch" / f"{adr}.md") in run("show", "a", cwd=repo).stdout

    assert "unknown prerequisite" in fails("new", "c", "--title", "C", "--after", "zzz", cwd=repo)
    assert "unknown architecture decision" in fails("new", "c", "--title", "C", "--arch", "nope", cwd=repo)
    assert "already exists" in fails("new", "a", "--title", "A", cwd=repo)
    assert "kebab-case" in fails("new", "Bad_Slug", "--title", "x", cwd=repo)


def test_ready_counts_the_work_waiting_behind_each_task(repo):
    for slug, after in (("a", []), ("b", ["a"]), ("c", ["b"]), ("d", [])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=repo)
    assert run("ready", cwd=repo).stdout == "a\ttodo\tA\t2\t\t\t\nd\ttodo\tD\t0\t\t\t\n"


def test_ready_for_a_target_starts_its_longest_chain_first(repo):
    # a0 has less work behind it than b but a longer chain to t; x and b's extra work aren't on the way to t.
    for slug, after in (("a0", []), ("a1", ["a0"]), ("a", ["a1"]), ("b", []), ("b1", ["b"]), ("b2", ["b"]), ("b3", ["b"]),
                        ("t", ["a", "b1", "b2", "b3"]), ("x", []), ("bx1", ["b"]), ("bx2", ["b"])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=repo)
    r = run("ready", "--for", "t", cwd=repo)
    assert r.stdout == "a0\ttodo\tA0\t3\t\t\t\t4\nb\ttodo\tB\t4\t\t\t\t3\n"
    assert r.stderr == ""
    assert run("ready", "--for", "a0", cwd=repo).stdout == "a0\ttodo\tA0\t0\t\t\t\t1\n"
    assert "unknown task" in fails("ready", "--for", "zzz", cwd=repo)
    assert "unknown task" in fails("ready", "--for", "", cwd=repo)


def test_ready_for_a_target_names_what_finishing_ready_tasks_will_not_free(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    for slug, after, extra in (("a", [], []), ("b", [], ["--needs", "user"]), ("c", [], []), ("d", ["c"], []), ("t", ["a", "b", "d"], [])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), *extra, cwd=repo)
    fill_question(Path(run("ask", "q", "--title", "Q", "--task", "d", "--blocks", "d", cwd=repo).stdout.strip()))
    run("start", "a", cwd=repo)
    (tmp_path / "data/tasks/todo/c.md").write_text((tmp_path / "data/tasks/todo/c.md").read_text().replace("after: []", "after: [gone]"))
    r = run("ready", "--for", "t", cwd=repo)
    assert [line.split("\t")[0] for line in r.stdout.splitlines()] == ["b"]
    assert r.stderr == "t also waits on: a (in-progress); b (needs user); c (unknown prerequisite gone); d (question q)\n"
    (tmp_path / "data/tasks/todo/c.md").write_text((tmp_path / "data/tasks/todo/c.md").read_text().replace("after: [gone]", "after: []"))
    assert [line.split("\t")[0] for line in run("ready", "--for", "t", cwd=repo).stdout.splitlines()] == ["c", "b"]
    run("done", "a", cwd=repo)
    run("start", "b", cwd=repo)
    run("done", "b", cwd=repo)
    assert run("ready", "--for", "t", cwd=repo).stderr == "t also waits on: d (question q)\n"
    assert run("ready", "--for", "a", cwd=repo).stderr == "a is already done\n"
    run("start", "c", cwd=repo)
    assert run("ready", "--for", "c", cwd=repo).stderr == "c itself: in-progress\n"


def test_ready_for_a_target_takes_the_longest_of_several_paths_and_stops_at_done_tasks(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    # r reaches t through a -> c and through b: its chain is the longer path, not their sum.
    for slug, after in (("r", []), ("a", ["r"]), ("b", ["r"]), ("c", ["a"]), ("t", ["b", "c"]), ("p", []), ("m", []), ("u", ["m"])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=repo)
    assert run("ready", "--for", "t", cwd=repo).stdout == "r\ttodo\tR\t4\t\t\t\t4\n"
    # A done task keeps its `after:` as history: what it once waited on isn't on the way to u.
    run("start", "m", cwd=repo)
    run("done", "m", cwd=repo)
    done_m = next((tmp_path / "data/tasks/done").glob("*/m.md"))
    done_m.write_text(done_m.read_text().replace("after: []", "after: [p]"))
    assert run("ready", "--for", "u", cwd=repo).stdout == "u\ttodo\tU\t0\t\t\t\t1\n"


def test_ready_reports_a_dependency_cycle_instead_of_crashing(repo):
    for slug, after in (("a", []), ("b", ["a"]), ("t", ["b"]), ("x", [])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=repo)
    path = repo / "docs/tasks/todo/a.md"
    path.write_text(path.read_text().replace("after: []", "after: [b]"))  # a hand edit; `sdd dep add` rejects it
    r = run("ready", cwd=repo)
    assert r.stdout == "x\ttodo\tX\t0\t\t\t\n"
    assert "dependency cycle: a -> b -> a" in r.stderr
    r = run("ready", "--json", cwd=repo)
    assert json.loads(r.stdout)["cycle"] == ["a", "b", "a"] and "dependency cycle: a -> b -> a" in r.stderr
    assert fails("ready", "--for", "t", cwd=repo) == "sdd: dependency cycle: a -> b -> a\n"


def test_brief_prints_the_task_and_everything_linked_to_it(repo):
    run("adr", "store", "--title", "Store", cwd=repo)
    adr = next((repo / "docs/arch").glob("*-store.md"))
    adr.write_text(adr.read_text().replace("## Decision\n", "## Decision\n\nKeep it in Redis.\n")
                   .replace("## Intent\n", "## Intent\n\nSessions survive a restart.\n")
                   .replace("## Context\n", "## Context\n\nSessions outgrew memory.\n") + "## Review checks\n\n- Every key has a TTL.\n")
    run("new", "a", "--title", "A", "--arch", adr.stem, cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    dependent = repo / "docs/tasks/todo/b.md"
    dependent.write_text(dependent.read_text().replace("## Acceptance criteria\n", "## Acceptance criteria\n\n- Calls a's export.\n")
                         .replace("## Notes\n", "## Notes\n\nPlans to cache it.\n"))
    fill_question(Path(run("ask", "ttl", "--title", "How long?", "--task", "a", cwd=repo).stdout.strip()))
    fill_doc(Path(run("doc", "new", "goal", cwd=repo).stdout.strip()))

    out = run("brief", "a", cwd=repo).stdout
    toc, body = out.split("\n\n=== status (sdd show)\n\n", 1)
    adr_title = f"architecture decision: arch/{adr.stem}.md (without Context, Alternatives considered, Consequences: --full)"
    sections = dict(s.split("\n\n", 1) for s in ("=== status (sdd show)\n\n" + body).split("\n=== ")[1:])
    assert toc.splitlines() == ["contents (bytes):"] + [f"  {len(text.rstrip().encode()):>6}  {title}" for title, text in
                                                       [("status (sdd show)", body.split("\n\n=== ")[0])] + list(sections.items())]
    assert body.startswith("slug: a\nstate: todo\n")
    assert f"=== {adr_title}\n\n" in out and "Keep it in Redis." in out and "Sessions outgrew memory." not in out
    assert "Sessions survive a restart." in out
    assert "=== question (open): questions/open/ttl.md" in out and "=== task: tasks/todo/a.md" in out
    assert "=== dependent task: tasks/todo/b.md (without Notes: --full)" in out and "Calls a's export." in out
    assert "Plans to cache it." not in out and "=== goal" not in out
    assert out.count("Every key has a TTL.") == 1
    assert out.rstrip().endswith("=== review checks (sdd checks --task)\n\n" + f"{adr.stem}\t\tStore\n  - Every key has a TTL.")
    full = run("brief", "a", "--full", cwd=repo).stdout
    assert "Sessions outgrew memory." in full and "Plans to cache it." in full

    review = run("brief", "a", "--review", cwd=repo).stdout
    assert "=== dependent task: tasks/todo/b.md (without Notes: --full)" in review and "=== goal: goal.md" in review
    assert review.rstrip().endswith("  - Every key has a TTL.")
    assert "unknown task" in fails("brief", "zzz", cwd=repo)


def test_brief_too_long_to_print_goes_to_a_file(repo):
    run("new", "a", "--title", "A", cwd=repo)
    task = repo / "docs/tasks/todo/a.md"
    task.write_text(task.read_text() + "x" * 30_000 + "\n")
    out = run("brief", "a", cwd=repo).stdout
    toc, note = out.rstrip().split("\n\n")
    path = Path(note.rsplit(" ", 1)[1])
    try:
        brief = path.read_text()
        assert note == f"The brief is {len(brief.encode())} bytes, too long to print in full: read it from {path}"
        assert brief.startswith(toc + "\n") and "x" * 30_000 in brief
    finally:
        path.unlink()


def brief_titles(out, word="decision"):
    return [line[4:].split(" (without")[0] for line in out.splitlines() if line.startswith("=== ") and word in line]


def add_check(repo, name, check):
    path = repo / f"docs/arch/{name}.md"
    path.write_text(path.read_text() + f"\n## Review checks\n\n- {check}\n")


def test_brief_follows_the_records_that_changed_a_linked_one(repo):
    base = adr(repo, "store", "--title", "Store", "--areas", "backend")
    keys = adr(repo, "store-keys", "--title", "Keys", "--areas", "backend", "--amends", base)
    ttl = adr(repo, "store-ttl", "--title", "TTL", "--areas", "web", "--amends", keys)
    (repo / f"docs/arch/{ttl}.md").write_text((repo / f"docs/arch/{ttl}.md").read_text().replace("## Decision\n", "## Decision\n\nKeys expire.\n"))
    add_check(repo, ttl, "Every key has a TTL.")
    add_check(repo, adr(repo, "tokens", "--title", "Tokens", "--areas", "web"), "Colors come from tokens.")
    run("new", "a", "--title", "A", "--arch", base, cwd=repo)
    run("new", "b", "--title", "B", "--arch", base, keys, cwd=repo)

    out = run("brief", "a", cwd=repo).stdout
    assert brief_titles(out) == [f"architecture decision: arch/{base}.md", f"architecture decision, amends {base}: arch/{keys}.md",
                                 f"architecture decision, amends {keys}: arch/{ttl}.md"]
    assert "Keys expire." in out
    checks = run("checks", "--task", "a", cwd=repo).stdout
    assert "Every key has a TTL." in checks and "Colors come from tokens." not in checks  # the amendment's checks, not its area's
    assert brief_titles(run("brief", "b", cwd=repo).stdout) == [  # a linked record is read at its own place, not as a follower
        f"architecture decision: arch/{base}.md", f"architecture decision: arch/{keys}.md", f"architecture decision, amends {keys}: arch/{ttl}.md"]

    newer = adr(repo, "store-redis", "--title", "Redis", "--supersedes", base)
    out = run("brief", "a", cwd=repo).stdout
    assert brief_titles(out) == [f"architecture decision: arch/{base}.md (superseded)", f"architecture decision, supersedes {base}: arch/{newer}.md"]
    assert f"\n\nSuperseded by {newer}: read that instead.\n" in out


def test_brief_prints_answered_questions_by_their_answer(repo):
    run("new", "a", "--title", "A", cwd=repo)
    path = Path(run("ask", "q", "--title", "Per key?", "--task", "a", cwd=repo).stdout.strip())
    fill_question(path, answer="Per key.")
    run("answer", "q", cwd=repo)
    out = run("brief", "a", cwd=repo).stdout
    assert brief_titles(out, "question") == ["question (answered): questions/answered/q.md"]
    assert "(without Question, Context: --full)" in out and "Per key." in out and "See limits.py" not in out
    assert "See limits.py" in run("brief", "a", "--full", cwd=repo).stdout


# Architecture decisions and business rules share one engine: the record tests run for both kinds.
Kind = namedtuple("Kind", "cmd dir label listing frozen flag")
KINDS = [Kind("adr", "arch", "architecture decision", ["adrs"], "Decision", "--arch"),
         Kind("rule", "rules", "business rule", ["rules", "--all"], "Rule", "--rule")]
each_kind = pytest.mark.parametrize("kind", KINDS, ids=[k.cmd for k in KINDS])


def record(repo, kind, slug, *args):
    return Path(run(kind.cmd, slug, *args, cwd=repo).stdout.strip()).stem


@each_kind
def test_accept_marks_proposed_records_accepted(repo, kind):
    name = record(repo, kind, "store", "--title", "Store")
    path = repo / f"docs/{kind.dir}/{name}.md"
    assert run("accept", name, cwd=repo).stdout == f"accepted {name}\n"
    assert "status: accepted" in path.read_text()
    assert "not proposed" in fails("accept", name, cwd=repo)
    assert "unknown architecture decision or business rule" in fails("accept", "nope", cwd=repo)


def test_dep_edits_frontmatter_and_rejects_cycles(repo):
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    run("new", "c", "--title", "C", cwd=repo)

    assert "dependency cycle: a -> b -> a" in fails("dep", "add", "a", "b", cwd=repo)
    assert "can't depend on itself" in fails("dep", "add", "a", "a", cwd=repo)
    run("dep", "add", "c", "a", "b", cwd=repo)
    assert "after: [a, b]" in (repo / "docs/tasks/todo/c.md").read_text()
    run("dep", "rm", "c", "a", cwd=repo)
    assert "after: [b]" in (repo / "docs/tasks/todo/c.md").read_text()
    assert "no such dependencies" in fails("dep", "rm", "c", "a", cwd=repo)


def test_rm_only_deletes_unreferenced_planned_tasks(repo):
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    assert "prerequisite of: b" in fails("rm", "a", cwd=repo)
    run("rm", "b", cwd=repo)
    run("rm", "a", cwd=repo)
    assert states(repo) == {}


def test_validate_reports_inconsistencies(repo):
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    assert run("validate", cwd=repo).stdout.endswith("ok: 2 tasks, 1 dependencies, 0 architecture decisions, 0 business rules, 0 open questions, 0 open ideas\n")

    (repo / "docs/tasks/todo/b.md").write_text("---\ntitle: B\nafter: [a, ghost]\narch: [missing-adr]\n---\n")
    (repo / "docs/tasks/todo/.gitkeep").unlink()
    (repo / "docs/tasks/done/not-a-date").mkdir(parents=True)
    (repo / "docs/tasks/done/not-a-date/a.md").write_text("---\ntitle: dup\n---\n")
    out = run("validate", cwd=repo, check=False)
    assert out.returncode == 1
    for msg in ("unknown prerequisite ghost", "unknown architecture decision missing-adr", "missing tasks/todo/.gitkeep",
                "not a YYYY-MM-DD date", "duplicate task slug a"):
        assert msg in out.stdout, msg


def test_validate_warns_when_a_claimed_task_has_unmet_prerequisites(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    run("start", "b", cwd=repo, check=False)  # refused: a isn't done
    assert states(repo)["b"] == "todo"
    run("start", "a", cwd=repo)
    (tmp_path / "data/tasks/todo/b.md").rename(tmp_path / "data/tasks/in-progress/b.md")
    out = run("validate", cwd=repo).stdout
    assert "warning: b is in-progress but prerequisites aren't done: a" in out


def test_render_labels_states(repo):
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", "--tech-debt", cwd=repo)
    out = run("render", cwd=repo).stdout
    assert '"a" [label="a\\n(todo)"];' in out
    assert '"b" [label="b\\n(tech-debt)" style=dashed];' in out
    assert '"a" -> "b";' in out


# --- questions -----------------------------------------------------------------------------


def fill_question(path, question="Per key or per user?", context="See limits.py; assumed per key meanwhile.", answer=""):
    text = path.read_text().split("\n## Question")[0]
    path.write_text(f"{text}\n## Question\n\n{question}\n\n## Context\n\n{context}\n\n## Answer\n\n{answer}\n")


def test_open_blocking_question_holds_a_task_like_a_prerequisite(repo):
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    run("adr", "limits", "--title", "Limits", cwd=repo)
    adr = next((repo / "docs/arch").glob("*-limits.md")).stem
    path = Path(run("ask", "per-key", "--title", "Per key?", "--task", "a", "--blocks", "b", "--arch", adr, cwd=repo).stdout.strip())
    assert path == repo / "docs/questions/open/per-key.md"
    assert f"tasks: [a]\narch: [{adr}]\nrules: []\nblocks: [b]\nasked: " in path.read_text()

    assert run("ready", cwd=repo).stdout == "a\ttodo\tA\t0\t\t\t\n"
    assert "ready: no, waiting on question per-key" in run("show", "b", cwd=repo).stdout
    assert "per-key\topen (blocks this task)" in run("show", "b", cwd=repo).stdout
    assert "per-key\topen\t" in run("show", "a", cwd=repo).stdout
    assert "already exists" in fails("ask", "per-key", "--title", "x", cwd=repo)
    assert "unknown task" in fails("ask", "other", "--title", "x", "--task", "zzz", cwd=repo)

    fill_question(path)
    assert run("questions", cwd=repo).stdout.startswith("per-key\topen\tPer key?\ta\tb\t20")
    assert run("questions", "--task", "b", cwd=repo).stdout.startswith("per-key")
    assert run("questions", "--arch", adr, cwd=repo).stdout.startswith("per-key")
    assert run("questions", "--task", "zzz", cwd=repo).stdout == ""

    assert "write the answer" in fails("answer", "per-key", cwd=repo)
    fill_question(path, answer="Per key.")
    run("answer", "per-key", cwd=repo)
    answered = repo / "docs/questions/answered/per-key.md"
    assert answered.is_file() and "answered: " in answered.read_text()
    assert run("questions", cwd=repo).stdout == ""
    assert "per-key\tanswered" in run("questions", "--all", cwd=repo).stdout
    assert run("ready", cwd=repo).stdout == "a\ttodo\tA\t0\t\t\t\nb\ttodo\tB\t0\t\t\t\n"
    assert "already answered" in fails("answer", "per-key", cwd=repo)


def test_questions_are_listed_by_how_much_they_hold_back(repo):
    for slug in ("a", "b", "c"):
        run("new", slug, "--title", slug.upper(), cwd=repo)
    run("ask", "old-unlinked", "--title", "x", "--task", "a", cwd=repo)
    run("ask", "blocks-two", "--title", "x", "--blocks", "a", "b", cwd=repo)
    run("ask", "blocks-one", "--title", "x", "--blocks", "c", "--task", "a", "b", "c", cwd=repo)
    run("ask", "links-two", "--title", "x", "--task", "a", "b", cwd=repo)
    old = repo / "docs/questions/open/old-unlinked.md"
    old.write_text(old.read_text().replace("asked: 20", "asked: 19"))
    order = [line.split("\t")[0] for line in run("questions", cwd=repo).stdout.splitlines()]
    assert order == ["blocks-two", "blocks-one", "links-two", "old-unlinked"]


def test_validate_requires_questions_to_stand_alone(repo):
    run("new", "a", "--title", "A", cwd=repo)
    path = Path(run("ask", "q", "--title", "Q", "--task", "a", cwd=repo).stdout.strip())
    out = run("validate", cwd=repo, check=False).stdout
    assert "empty `## Question` section" in out and "empty `## Context` section" in out

    fill_question(path, answer="Done")
    out = run("validate", cwd=repo).stdout
    assert "has an answer but is still open" in out

    path.write_text("---\ntitle: Q\ntasks: [ghost]\narch: [nope]\nblocks: []\n---\n\n## Question\n\nQ\n\n## Context\n\nC\n\n## Answer\n")
    out = run("validate", cwd=repo, check=False).stdout
    assert "unknown task ghost in tasks" in out and "unknown architecture decision nope" in out

    path.write_text("---\ntitle: Q\ntasks: []\narch: []\nblocks: []\n---\n\n## Question\n\nQ\n\n## Context\n\nC\n\n## Answer\n")
    assert "links to no task, architecture decision or business rule" in run("validate", cwd=repo).stdout


def test_a_task_waits_until_the_records_its_brief_reads_are_accepted(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    base = adr(repo, "store", "--title", "Store")
    run("accept", base, cwd=repo)
    amend = adr(repo, "store-ttl", "--title", "TTL", "--amends", base)
    rule = Path(run("rule", "keep-it", "--title", "Keep it", cwd=repo).stdout.strip()).stem
    run("new", "a", "--title", "A", "--arch", base, cwd=repo)  # held through the proposed amendment its brief reads
    run("new", "b", "--title", "B", "--rule", rule, cwd=repo)
    run("new", "c", "--title", "C", "--after", "a", cwd=repo)

    assert run("ready", cwd=repo).stdout == ""
    assert f"a is waiting on: proposed {amend}" in fails("start", "a", cwd=repo)
    assert f"ready: no, waiting on proposed {rule}" in run("show", "b", cwd=repo).stdout
    assert f"also waits on: a (proposed {amend})" in run("ready", "--for", "c", cwd=repo).stderr

    run("accept", amend, rule, cwd=repo)
    assert {line.split("\t")[0] for line in run("ready", cwd=repo).stdout.splitlines()} == {"a", "b"}


def test_a_claimed_task_may_be_held_by_a_question_but_not_a_done_one(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    run("start", "a", cwd=repo)
    fill_question(Path(run("ask", "q", "--title", "Q", "--blocks", "a", "b", "--task", "a", cwd=repo).stdout.strip()))
    assert "blocked by open questions" not in run("validate", cwd=repo).stdout  # held for a decision, by design
    assert "b is waiting on: question q" in fails("start", "b", cwd=repo)
    run("done", "a", cwd=repo)
    assert "a is done but blocked by open questions: q" in run("validate", cwd=repo).stdout


# --- ADRs, specs and context ---------------------------------------------------------------


def adr(repo, slug, *args):
    return next((repo / "docs/arch").glob(f"*-{slug}.md")).stem if not args else Path(run("adr", slug, *args, cwd=repo).stdout.strip()).stem


@each_kind
def test_records_amend_and_supersede(repo, kind):
    old = record(repo, kind, "limits", "--title", "Limits in memory", "--areas", "backend/rate-limiting")
    path = repo / f"docs/{kind.dir}/{old}.md"
    text = path.read_text()
    assert text.startswith(f"---\ntitle: Limits in memory\nstatus: proposed\ndate: ") and "areas: [backend/rate-limiting]" in text
    assert f"\n## {kind.frozen}\n" in text

    amend = record(repo, kind, "limits-keys", "--title", "Limits keyed per API key", "--areas", "backend/rate-limiting", "--amends", old)
    assert f"amended-by: [{amend}]" in path.read_text() and "status: proposed" in path.read_text()
    new = record(repo, kind, "limits-redis", "--title", "Limits in Redis", "--supersedes", old)
    assert f"superseded-by: [{new}]" in path.read_text() and "status: superseded" in path.read_text()
    assert f"unknown {kind.label}" in fails(kind.cmd, "x", "--title", "x", "--amends", "nope", cwd=repo)
    assert "already exists" in fails("rule" if kind.cmd == "adr" else "adr", "limits", "--title", "x", cwd=repo)

    out = run(*kind.listing, cwd=repo).stdout
    assert f"{old}\tsuperseded\t0\tbackend/rate-limiting\tLimits in memory" in out
    assert run(*kind.listing, "--area", "backend", cwd=repo).stdout.count("\n") == 2
    assert run("areas", cwd=repo).stdout == "2\tbackend/rate-limiting\n"


def test_rules_lists_the_rules_in_force(repo):
    old = record(repo, KINDS[1], "cap", "--title", "At most 3 pictures a day")
    new = record(repo, KINDS[1], "cap-five", "--title", "At most 5 pictures a day", "--supersedes", old)
    assert [line.split("\t")[0] for line in run("rules", cwd=repo).stdout.splitlines()] == [new]


def test_context_ranks_foundations_and_matches_areas_or_words(repo):
    base = adr(repo, "stack", "--title", "Go with SQLite", "--areas", "backend")
    auth = adr(repo, "sessions", "--title", "Sessions in Redis", "--areas", "backend/auth")
    web = adr(repo, "tokens", "--title", "CSS tokens", "--areas", "web/design")
    for i in range(4):
        run("new", f"t{i}", "--title", f"T{i}", "--arch", base, cwd=repo)
    run("new", "login", "--title", "Login", "--arch", auth, cwd=repo)
    run("spec", "data-model", "--title", "Data model", "--areas", "backend/db", "--arch", base, cwd=repo)
    run("new", "schema", "--title", "Schema", "--spec", "data-model", cwd=repo)
    q = Path(run("ask", "q", "--title", "Q", "--task", "login", "--arch", auth, cwd=repo).stdout.strip())

    out = run("context", "--area", "backend/auth", cwd=repo).stdout
    assert f"  {base}\tproposed\t5 refs" in out.split("matching ADRs:")[0]
    assert f"  {auth}\tproposed\t1 refs\tSessions in Redis" in out.split("matching ADRs:")[1]
    assert web not in out
    assert "  login\ttodo\tLogin" in out and "  t0" not in out.split("tasks referencing")[1]
    assert "  q\topen\tQ" in out

    out = run("context", "--grep", "redis", cwd=repo).stdout
    assert auth in out.split("matching ADRs:")[1]
    out = run("context", "--area", "backend/db", cwd=repo).stdout
    assert "  data-model\tData model" in out
    assert "  schema\ttodo\tSchema" in out
    assert "showing only the foundations" in run("context", cwd=repo).stdout
    assert "specs:\n  " + str(repo / "docs/specs/data-model.md") in run("show", "schema", cwd=repo).stdout


def test_context_finds_the_adrs_cited_in_the_code_a_feature_touches(repo, tmp_path):
    cited = adr(repo, "ttl", "--title", "Keys expire", "--areas", "backend")
    other = adr(repo, "unrelated", "--title", "Unrelated", "--areas", "backend")
    src = repo / "src/store"
    src.mkdir(parents=True)
    (src / "cache.py").write_text(f"TTL = 60  # every key expires (adr: {cited})\n# stale (adr: 2020-01-01-gone)\n")
    (repo / ".gitignore").write_text("build/\n")
    (repo / "src/build").mkdir()
    (repo / "src/build/x.py").write_text(f"# adr: {other}\n")

    for path in ("src", "src/store/cache.py"):
        out = run("context", "--path", path, cwd=repo).stdout
        matching = out.split("matching ADRs:")[1].split("matching business rules:")[0]
        assert f"  {cited}\tproposed\t0 refs\tKeys expire (cited in the code)" in matching
        assert other not in matching
        assert "cited in the code but unknown (renamed or never written?): adr: 2020-01-01-gone" in out
    assert "no such file or directory" in fails("context", "--path", "nope", cwd=repo)

    outside = tmp_path / "outside"  # not a git repo: the files are walked, binaries skipped
    (outside / ".hidden").mkdir(parents=True)
    (outside / "a.py").write_text(f"# adr: {cited}\n")
    (outside / "b.bin").write_bytes(f"\0adr: {other}\n".encode())
    (outside / ".hidden/c.py").write_text(f"# adr: {other}\n")
    matching = run("context", "--path", outside, cwd=repo).stdout.split("matching ADRs:")[1].split("matching business rules:")[0]
    assert cited in matching and other not in matching


def test_specs_open_with_the_sections_their_readers_need(repo):
    path = Path(run("spec", "export", "--title", "Export", "--areas", "cli", "--feature", cwd=repo).stdout.strip())
    assert path.read_text().endswith("# Export\n\n## Goal\n\n## How it works\n\n## Shape\n")
    assert Path(run("spec", "plain", "--title", "Plain", cwd=repo).stdout.strip()).read_text().endswith("# Plain\n\n## Summary\n")


def test_link_adds_references_to_done_tasks(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    a = adr(repo, "x", "--title", "X")
    run("spec", "s", "--title", "S", cwd=repo)
    run("new", "t", "--title", "T", cwd=repo)
    run("start", "t", cwd=repo)
    run("done", "t", cwd=repo)
    run("link", "t", "--arch", a, "--spec", "s", cwd=repo)
    text = next((tmp_path / "data/tasks/done").glob("*/t.md")).read_text()
    assert f"arch: [{a}]" in text and "spec: [s]" in text
    assert "unknown spec" in fails("link", "t", "--spec", "nope", cwd=repo)


def test_repeated_list_flags_accumulate(repo):
    for slug in ("a", "b"):
        run("new", slug, "--title", slug.upper(), cwd=repo)
    x, y = adr(repo, "x", "--title", "X"), adr(repo, "y", "--title", "Y")
    path = Path(run("ask", "q", "--title", "Q", "--task", "a", "--task", "b", "--arch", x, "--arch", y, cwd=repo).stdout.strip())
    assert f"tasks: [a, b]\narch: [{x}, {y}]" in path.read_text()
    run("new", "c", "--title", "C", "--after", "a", "--after", "b", cwd=repo)
    assert "after: [a, b]" in (repo / "docs/tasks/todo/c.md").read_text()


def test_link_edits_questions_and_adrs_too(repo):
    for slug in ("a", "b"):
        run("new", slug, "--title", slug.upper(), cwd=repo)
    old, new = adr(repo, "old", "--title", "Old"), adr(repo, "new", "--title", "New")
    run("accept", old, cwd=repo)
    q = Path(run("ask", "q", "--title", "Q", "--task", "a", cwd=repo).stdout.strip())
    fill_question(q)

    run("link", "q", "--task", "b", "--blocks", "b", "--arch", old, cwd=repo)
    assert f"tasks: [a, b]\narch: [{old}]\nrules: []\nblocks: [b]" in q.read_text()
    assert "ready: no, waiting on question q" in run("show", "b", cwd=repo).stdout

    run("link", new, "--amends", old, cwd=repo)
    assert f"amends: [{old}]" in (repo / f"docs/arch/{new}.md").read_text()
    old_text = (repo / f"docs/arch/{old}.md").read_text()
    assert f"amended-by: [{new}]" in old_text and "status: accepted" in old_text
    run("validate", cwd=repo)  # an accepted ADR takes frontmatter links

    assert "doesn't apply to a question" in fails("link", "q", "--spec", "s", cwd=repo)
    assert "doesn't apply to a task" in fails("link", "a", "--blocks", "b", cwd=repo)
    assert "can't amend itself" in fails("link", new, "--amends", new, cwd=repo)
    assert "unknown task, question, idea, spec, architecture decision or business rule" in fails("link", "zzz", "--arch", old, cwd=repo)
    assert "nothing to link" in fails("link", "a", cwd=repo)
    run("new", "q", "--title", "Task named like the question", cwd=repo)
    assert "pass --as task|question" in fails("link", "q", "--arch", new, cwd=repo)
    run("link", "q", "--as", "task", "--arch", new, cwd=repo)
    assert f"arch: [{new}]" in (repo / "docs/tasks/todo/q.md").read_text()


def test_needs_marks_tasks_an_agent_cannot_do_alone(repo):
    run("new", "smoke", "--title", "Live smoke", "--needs", "user", "secret", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    assert "needs: [user, secret]" in (repo / "docs/tasks/todo/smoke.md").read_text()
    assert run("ready", cwd=repo).stdout == "a\ttodo\tA\t0\t\t\t\nsmoke\ttodo\tLive smoke\t0\tuser,secret\t\t\n"
    assert "needs: user, secret" in run("show", "smoke", cwd=repo).stdout
    assert "needs:" not in run("show", "a", cwd=repo).stdout


def test_user_review_says_what_the_user_checks_and_round_trips(repo):
    text = 'Check "deploy: prod" on the cluster # banner too'
    path = Path(run("new", "deploy", "--title", "Deploy", "--user-review", f"  {text} ", cwd=repo).stdout.strip())
    run("new", "a", "--title", "A", cwd=repo)
    assert f"\nuser-review: {text}\n" in path.read_text()
    assert f"\nuser review: {text}\n" in run("show", "deploy", cwd=repo).stdout
    assert "user review" not in run("show", "a", cwd=repo).stdout
    assert f"\nuser review: {text}\n" in run("brief", "deploy", cwd=repo).stdout
    assert f"\nuser review: {text}\n" in run("brief", "deploy", "--review", cwd=repo).stdout
    assert run("ready", cwd=repo).stdout == f"a\ttodo\tA\t0\t\t\t\ndeploy\ttodo\tDeploy\t0\t\t\t{text}\n"
    other = 'Look at "x: y" # z'
    assert run("set", "deploy", "--user-review", other, cwd=repo).stdout == "updated deploy\n"
    assert f"\nuser-review: {other}\n" in path.read_text() and text not in path.read_text()
    assert f"\nuser review: {other}\n" in run("show", "deploy", cwd=repo).stdout
    assert "ok:" in run("validate", cwd=repo).stdout


def test_set_user_review_replaces_it_in_any_state_and_no_text_removes_it(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", "--user-review", "the layout", cwd=repo)
    run("start", "a", cwd=repo)
    run("set", "a", "--user-review", "the layout on mobile", cwd=repo)
    assert "\nuser-review: the layout on mobile\n" in (tmp_path / "data/tasks/in-progress/a.md").read_text()
    run("done", "a", cwd=repo)
    done = next((tmp_path / "data/tasks/done").glob("*/a.md"))
    run("set", "a", "--user-review", cwd=repo)
    assert "user-review" not in done.read_text() and "title: A\n" in done.read_text()
    run("set", "a", "--user-review", "again", "--areas", "web", cwd=repo)
    assert "\nuser-review: again\n" in done.read_text() and "areas: [web]" in done.read_text()


def test_user_review_refuses_an_empty_or_multiline_text_and_anything_but_a_task(repo):
    for value in ("", "  ", "a\nuser-review: b", "a\rb", "x\fworker: light", "a b"):
        assert "--user-review" in fails("new", "a", "--title", "A", "--user-review", value, cwd=repo)
    assert not (repo / "docs/tasks/todo/a.md").exists()
    path = Path(run("new", "a", "--title", "A", "--user-review", "the layout", cwd=repo).stdout.strip())
    before = path.read_text()
    for value in ("", "  ", "a\nstatus: done"):
        assert "--user-review" in fails("set", "a", "--user-review", value, cwd=repo)
    assert path.read_text() == before

    a = adr(repo, "store", "--title", "Store")
    assert f"--user-review applies only to a task; {a} is an architecture decision" in fails("set", a, "--user-review", "x", cwd=repo)
    spec = Path(run("spec", "export", "--title", "Export", cwd=repo).stdout.strip())
    task = Path(run("new", "export", "--title", "Export", cwd=repo).stdout.strip())
    run("set", "export", "--user-review", "the file", cwd=repo)
    assert "user-review: the file" in task.read_text() and "user-review" not in spec.read_text()
    assert "--user-review applies only to a task; export is a spec" in fails("set", "export", "--as", "spec", "--user-review", "x", cwd=repo)
    assert "--title and --user-review never apply to the same thing" in fails("set", "export", "--title", "X", "--user-review", "x", cwd=repo)
    assert "--title doesn't apply to a task" in fails("set", "a", "--title", "X", cwd=repo)
    assert "nothing to set: give --title, --areas or --user-review" in fails("set", "a", cwd=repo)
    assert "--user-review" in run("set", "--help", cwd=repo).stdout


def test_validate_fails_on_an_empty_user_review(repo):
    path = Path(run("new", "a", "--title", "A", cwd=repo).stdout.strip())
    path.write_text(path.read_text().replace("title: A\n", "title: A\nuser-review:\n"))
    out = run("validate", cwd=repo, check=False)
    assert out.returncode == 1 and f"{path}: user-review is empty" in out.stdout


def test_questions_since_lists_what_a_run_raised(shared):
    fill_question(Path(run("ask", "before", "--title", "Before", "--task", "a", cwd=shared).stdout.strip()))
    commit_all(shared, "ask before")
    start = git("rev-parse", "HEAD", cwd=shared)
    fill_question(Path(run("ask", "during", "--title", "During", "--task", "a", cwd=shared).stdout.strip()))
    commit_all(shared, "ask during")
    assert [l.split("\t")[0] for l in run("questions", "--since", start, cwd=shared).stdout.splitlines()] == ["during"]
    assert "bad revision" in fails("questions", "--since", "nope", cwd=shared)


def test_defer_hides_a_question_until_its_tasks_are_done(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "t", "--title", "T", cwd=repo)
    fill_question(Path(run("ask", "q", "--title", "Q", "--task", "t", cwd=repo).stdout.strip()))
    run("defer", "q", "--until", "t", cwd=repo)
    assert run("questions", cwd=repo).stdout == ""
    assert "q\tdeferred until t\tQ" in run("questions", "--all", cwd=repo).stdout
    run("start", "t", cwd=repo)
    run("done", "t", cwd=repo)
    assert run("questions", cwd=repo).stdout.startswith("q\topen\tQ")


def test_stale_questions_link_only_done_tasks(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    for slug in ("shipped", "live"):
        run("new", slug, "--title", slug, cwd=repo)
    run("start", "shipped", cwd=repo)
    run("done", "shipped", cwd=repo)
    store = adr(repo, "store", "--title", "Store", "--areas", "backend")
    for slug, links in (("stale", ["--task", "shipped"]), ("relinked", ["--task", "shipped", "--blocks", "live"]), ("on-live", ["--task", "live"]),
                        ("on-a-decision", ["--arch", store]), ("deferred", ["--task", "shipped"])):
        fill_question(Path(run("ask", slug, "--title", slug, *links, cwd=repo).stdout.strip()))
    run("defer", "deferred", "--until", "live", cwd=repo)
    assert [line.split("\t")[0] for line in run("questions", "--stale", cwd=repo).stdout.splitlines()] == ["stale"]
    assert "warning: 1 open questions link only done tasks" in run("validate", cwd=repo).stdout


# --- ideas ---------------------------------------------------------------------------------


def fill_idea(path, idea="SSO through the identity provider.", context="Came up in login; see auth.py.", outcome=""):
    text = path.read_text().split("\n## Idea")[0]
    path.write_text(f"{text}\n## Idea\n\n{idea}\n\n## Context\n\n{context}\n\n## Outcome\n\n{outcome}\n")


def test_ideas_are_never_startable_and_wait_on_their_prerequisites(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "login", "--title", "Login", cwd=repo)
    path = Path(run("idea", "sso", "--title", "SSO", "--areas", "backend/auth", "--after", "login", "--task", "login", cwd=repo).stdout.strip())
    assert path == tmp_path / "data/ideas/open/sso.md"
    assert "areas: [backend/auth]\nafter: [login]\ntasks: [login]\narch: []\nrules: []\nraised: " in path.read_text()
    fill_idea(path)
    assert "already exists" in fails("idea", "sso", "--title", "x", cwd=repo)
    assert "unknown task" in fails("idea", "other", "--title", "x", "--after", "zzz", cwd=repo)

    assert [line.split("\t")[0] for line in run("ready", cwd=repo).stdout.splitlines()] == ["login"]
    assert run("ideas", cwd=repo).stdout.startswith("sso\twaiting on login\tSSO\tbackend/auth\t20")
    assert run("ideas", "--ready", cwd=repo).stdout == ""

    fill_idea(Path(run("idea", "audit", "--title", "Audit", "--areas", "backend", cwd=repo).stdout.strip()))
    fill_idea(Path(run("idea", "themes", "--title", "Themes", "--areas", "web", cwd=repo).stdout.strip()))
    old = tmp_path / "data/ideas/open/themes.md"
    old.write_text(old.read_text().replace("raised: 20", "raised: 19"))
    assert [line.split("\t")[0] for line in run("ideas", cwd=repo).stdout.splitlines()] == ["themes", "audit", "sso"]
    assert [line.split("\t")[0] for line in run("ideas", "--area", "backend", cwd=repo).stdout.splitlines()] == ["audit", "sso"]

    run("start", "login", cwd=repo)
    run("done", "login", cwd=repo)
    assert run("ideas", "--ready", "--area", "backend/auth", cwd=repo).stdout.startswith("sso\tready\tSSO")


def test_close_idea_needs_an_outcome_and_records_what_it_became(repo):
    run("new", "login", "--title", "Login", cwd=repo)
    path = Path(run("idea", "sso", "--title", "SSO", "--areas", "backend", cwd=repo).stdout.strip())
    fill_idea(path)
    assert "under `## Outcome` first" in fails("close-idea", "sso", cwd=repo)
    assert "unknown task, architecture decision, business rule or spec" in fails("close-idea", "sso", "--into", "zzz", cwd=repo)

    fill_idea(path, outcome="Planned as login.")
    run("close-idea", "sso", "--into", "login", cwd=repo)
    closed = repo / "docs/ideas/closed/sso.md"
    assert not path.exists() and "into: [login]" in closed.read_text() and "closed: " in closed.read_text()
    assert run("ideas", cwd=repo).stdout == ""
    assert run("ideas", "--all", cwd=repo).stdout.startswith("sso\tclosed\tSSO")
    assert "already closed" in fails("close-idea", "sso", cwd=repo)
    assert "is closed" in fails("dep", "add", "sso", "login", cwd=repo)
    run("validate", cwd=repo)


def test_validate_requires_ideas_to_stand_alone(repo):
    shutil.rmtree(repo / "docs/ideas")  # set up before ideas existed: their directories aren't required yet
    run("validate", cwd=repo)

    path = Path(run("idea", "sso", "--title", "SSO", cwd=repo).stdout.strip())
    out = run("validate", cwd=repo, check=False).stdout
    assert "empty `## Idea` section" in out and "empty `## Context` section" in out

    fill_idea(path)
    out = run("validate", cwd=repo).stdout
    assert "no areas, so `sdd context` won't show it" in out and "1 open ideas" in out

    path.write_text("---\ntitle: SSO\nareas: [x]\nafter: [ghost]\ntasks: []\narch: [nope]\ninto: [gone]\n---\n\n## Idea\n\nI\n\n## Context\n\nC\n")
    out = run("validate", cwd=repo, check=False).stdout
    for msg in ("unknown task ghost in after", "unknown architecture decision nope", "unknown task, architecture decision, business rule or spec gone in into"):
        assert msg in out, msg

    (repo / "docs/ideas/closed").mkdir(exist_ok=True)
    path.rename(repo / "docs/ideas/closed/sso.md")
    assert "closed without an `## Outcome`" in run("validate", cwd=repo, check=False).stdout


def test_context_lists_the_ideas_in_the_areas_being_planned(repo):
    auth = adr(repo, "sessions", "--title", "Sessions", "--areas", "backend/auth")
    fill_idea(Path(run("idea", "sso", "--title", "SSO", "--areas", "backend/auth", cwd=repo).stdout.strip()))
    fill_idea(Path(run("idea", "expiry", "--title", "Expiry", "--arch", auth, cwd=repo).stdout.strip()))
    fill_idea(Path(run("idea", "themes", "--title", "Themes", "--areas", "web", cwd=repo).stdout.strip()), idea="Dark mode via redis-backed prefs.")

    ideas = run("context", "--area", "backend", cwd=repo).stdout.split("ideas in these areas")[1]
    assert "  sso\tready\tSSO" in ideas and "  expiry\tready\tExpiry" in ideas and "themes" not in ideas
    assert "  themes\tready" in run("context", "--grep", "redis", cwd=repo).stdout.split("ideas in these areas")[1]


def test_dep_and_link_edit_ideas_and_rm_keeps_their_prerequisites(repo):
    for slug in ("a", "b"):
        run("new", slug, "--title", slug.upper(), cwd=repo)
    x = adr(repo, "x", "--title", "X")
    path = Path(run("idea", "i", "--title", "I", cwd=repo).stdout.strip())

    run("dep", "add", "i", "a", "b", cwd=repo)
    assert "after: [a, b]" in path.read_text()
    run("dep", "rm", "i", "b", cwd=repo)
    assert "after: [a]" in path.read_text()
    assert "unknown task" in fails("dep", "add", "i", "zzz", cwd=repo)
    assert "ideas wait on a: i" in fails("rm", "a", cwd=repo)

    run("link", "i", "--task", "b", "--arch", x, "--areas", "web", cwd=repo)
    text = path.read_text()
    assert "areas: [web]" in text and "tasks: [b]" in text and f"arch: [{x}]" in text
    assert "doesn't apply to an idea" in fails("link", "i", "--blocks", "a", cwd=repo)


def test_validate_flags_adrs_that_read_as_specs(repo):
    a = adr(repo, "big", "--title", "Big", "--areas", "x")
    path = repo / f"docs/arch/{a}.md"
    path.write_text(path.read_text() + "filler\n" * 100)
    out = run("validate", cwd=repo).stdout
    assert "over 100 lines" in out and "no alternatives" not in out
    # Accepted, the body changes only with the user's agreement, so the length isn't nagged about.
    path.write_text(path.read_text().replace("status: proposed", "status: accepted"))
    out = run("validate", cwd=repo).stdout
    assert "over 100 lines" not in out and "no alternatives considered" in out
    path.write_text(path.read_text().replace("status: accepted", "status: done"))
    assert "status must be one of" in run("validate", cwd=repo, check=False).stdout


def test_checks_collects_review_checks_by_area_or_task(repo):
    db = adr(repo, "migrations", "--title", "Reversible migrations", "--areas", "backend/db")
    (repo / f"docs/arch/{db}.md").write_text((repo / f"docs/arch/{db}.md").read_text() + "\n## Review checks\n\n- Every migration has a down step.\n")
    run("spec", "api", "--title", "API conventions", "--areas", "backend/api", cwd=repo)
    (repo / "docs/specs/api.md").write_text((repo / "docs/specs/api.md").read_text() + "\n## Review checks\n\n- New endpoints are in `openapi.yaml`\n  and the client.\nprose\n")
    old = adr(repo, "old", "--title", "Old", "--areas", "backend/db")
    (repo / f"docs/arch/{old}.md").write_text((repo / f"docs/arch/{old}.md").read_text() + "\n## Review checks\n\n- Stale check.\n")
    adr(repo, "newer", "--title", "Newer", "--supersedes", old)
    run("new", "schema", "--title", "Schema", "--arch", db, cwd=repo)

    out = run("checks", cwd=repo).stdout
    assert f"{db}\tbackend/db\tReversible migrations\n  - Every migration has a down step.\n" in out
    assert "api\tbackend/api\tAPI conventions\n  - New endpoints are in `openapi.yaml`\n    and the client.\n" in out
    assert "Stale check" not in out
    assert "api" not in run("checks", "--area", "backend/db", cwd=repo).stdout
    assert "api" not in run("checks", "--task", "schema", cwd=repo).stdout and db in run("checks", "--task", "schema", cwd=repo).stdout
    out = run("validate", cwd=repo).stdout
    assert "api.md: `## Review checks` has lines that aren't bullets" in out
    (repo / "docs/specs/api.md").write_text((repo / "docs/specs/api.md").read_text().replace("prose\n", "".join(f"- c{i}\n" for i in range(10))))
    assert "over 10 review checks" in run("validate", cwd=repo).stdout


def test_checks_for_a_task_are_those_its_brief_reads_not_its_areas(repo):
    db = adr(repo, "migrations", "--title", "Migrations", "--areas", "backend/db")
    add_check(repo, db, "Every migration has a down step.")
    add_check(repo, adr(repo, "indexes", "--title", "Indexes", "--areas", "backend/db"), "Every index is named.")
    add_check(repo, adr(repo, "migrations-locks", "--title", "Locks", "--areas", "web", "--amends", db), "Migrations take no table lock.")
    old = adr(repo, "pool", "--title", "Pool", "--areas", "backend/db")
    add_check(repo, old, "Old pool check.")
    add_check(repo, adr(repo, "pool-v2", "--title", "Pool v2", "--areas", "ops", "--supersedes", old), "Pools are sized per host.")
    write_spec(repo, "schema", "# Schema\n\n## Review checks\n\n- Tables have a primary key.\n", areas="backend/db")
    write_spec(repo, "orm", "# ORM\n\n## Summary\n\nS.\n\n## Review checks\n\n- Queries go through the ORM.\n", areas="backend")
    run("new", "t", "--title", "T", "--arch", db, old, "--spec", "schema", "--uses", "orm", cwd=repo)

    own = ["Every migration has a down step.", "Migrations take no table lock.", "Pools are sized per host.", "Tables have a primary key."]
    checks = run("checks", "--task", "t", cwd=repo).stdout
    assert all(c in checks for c in own)
    assert "Every index is named." not in checks and "Old pool check." not in checks and "Queries go through the ORM." not in checks
    for args in ([], ["--review"]):
        out = run("brief", "t", *args, cwd=repo).stdout.split("=== review checks (sdd checks --task)\n\n")[1]
        assert out.rstrip() == checks.rstrip()

    both = run("checks", "--task", "t", "--area", "backend/db", cwd=repo).stdout
    assert all(both.count(c) == 1 for c in [*own, "Every index is named."])
    by_area = run("checks", "--area", "backend/db", cwd=repo).stdout
    assert "Every index is named." in by_area and "Migrations take no table lock." not in by_area


def test_validate_warns_when_an_area_collects_too_many_review_checks(repo):
    for i, area in enumerate(["backend/api", "backend/api", "backend/api", "backend/db"]):
        path = repo / f"docs/arch/{adr(repo, f'r{i}', '--title', f'R{i}', '--areas', area)}.md"
        path.write_text(path.read_text() + "\n## Review checks\n\n" + "".join(f"- c{j}\n" for j in range(7)))
    out = run("validate", cwd=repo).stdout
    assert "warning: area backend/api collects 21 review checks from 3 records" in out and "area backend/db" not in out


def test_amended_adrs_are_listed_to_consolidate(repo):
    base, other = adr(repo, "store", "--title", "Store"), adr(repo, "queue", "--title", "Queue")
    own = adr(repo, "store-keys", "--title", "Keys", "--amends", base)
    deep = adr(repo, "store-ttl", "--title", "TTL", "--amends", own)
    shared = adr(repo, "store-queue", "--title", "Both", "--amends", base, other)
    run("accept", base, other, own, shared, cwd=repo)
    run("new", "a", "--title", "A", "--arch", deep, cwd=repo)
    run("new", "b", "--title", "B", "--arch", other, cwd=repo)

    assert run("adrs", "--amended", cwd=repo).stdout.splitlines() == [f"{base}\t3\t1\t{own},{deep} (proposed)\t{shared}", f"{other}\t1\t1\t\t{shared}"]
    out = run("validate", cwd=repo).stdout
    assert (f"warning: {base} has 3 amendments, linked by 1 live tasks: restate it in one record (maintenance.md; `sdd adrs --amended`)" in out
            and f"warning: {other} has" not in out)

    # Consolidating the store supersedes its own amendments; the shared one now changes only the queue.
    adr(repo, "store-as-it-stands", "--title", "Store", "--supersedes", base, own, deep)
    assert run("adrs", "--amended", cwd=repo).stdout.splitlines() == [f"{other}\t1\t1\t{shared}\t"]

    # A legacy ADR has no frontmatter to record a successor in, so it can't be consolidated.
    (repo / "docs/arch/0001-old.md").write_text("# Old\n\n- Status: accepted\n")
    path = repo / f"docs/arch/{adr(repo, 'old-fix', '--title', 'Fix')}.md"
    path.write_text(path.read_text().replace("amends: []", "amends: [0001-old]"))
    assert "0001-old" not in run("adrs", "--amended", cwd=repo).stdout


def test_record_templates_say_what_the_record_is_for(repo):
    for kind, sections in ((KINDS[0], ["Intent", "Context", "Decision", "Alternatives considered", "Consequences"]),
                           (KINDS[1], ["Rule", "Why", "Questions it answers"])):
        text = (repo / f"docs/{kind.dir}/{record(repo, kind, kind.cmd + '-x', '--title', 'X')}.md").read_text()
        assert [line[3:] for line in text.splitlines() if line.startswith("## ")] == sections


@pytest.mark.parametrize("kind,section,fill", [(KINDS[0], "Intent", "Sessions survive a restart."),
                                               (KINDS[1], "Questions it answers", "- Does a repost count? Yes.")], ids=["adr", "rule"])
def test_validate_asks_proposed_records_what_they_are_for(repo, kind, section, fill):
    name = record(repo, kind, "store", "--title", "Store", "--areas", "x")
    path = repo / f"docs/{kind.dir}/{name}.md"
    assert f"warning: {path}: empty or missing `## {section}`" in run("validate", cwd=repo, check=False).stdout
    path.write_text(path.read_text().replace(f"## {section}\n", f"## {section}\n\n{fill}\n"))
    assert f"`## {section}`" not in run("validate", cwd=repo, check=False).stdout
    # Older accepted records have no such section: nothing to nag about.
    path.write_text(path.read_text().replace(f"## {section}\n\n{fill}\n", "").replace("status: proposed", "status: accepted"))
    assert f"`## {section}`" not in run("validate", cwd=repo, check=False).stdout


@each_kind
def test_amending_warns_to_restate_the_record_instead(repo, kind):
    old = record(repo, kind, "limits", "--title", "Limits")
    r = run(kind.cmd, "limits-keys", "--title", "Keys", "--amends", old, cwd=repo)
    assert (f"warning: {old} now has 1 amendments: a decision split over several records is read with all of them; "
            f"when this change refines {old}, restate {old} in place instead (planning.md, \"Changing a record\")\n") == r.stderr
    later = record(repo, kind, "limits-ttl", "--title", "TTL")
    assert f"warning: {old} now has 2 amendments" in run("link", later, "--amends", old, cwd=repo).stderr
    assert run(kind.cmd, "other", "--title", "Other", cwd=repo).stderr == ""


def test_restating_a_record_supersedes_the_amendments_folded_into_it(repo):
    base = adr(repo, "store", "--title", "Store")
    keys = adr(repo, "store-keys", "--title", "Keys", "--amends", base)
    ttl = adr(repo, "store-ttl", "--title", "TTL", "--amends", base)
    run("accept", base, keys, ttl, cwd=repo)
    run("new", "a", "--title", "A", "--arch", base, cwd=repo)
    assert run("adrs", "--amended", cwd=repo).stdout.splitlines() == [f"{base}\t2\t1\t{keys},{ttl}\t"]

    # The base now says what the keys amendment did; the TTL one still stands.
    run("link", base, "--supersedes", keys, cwd=repo)
    out = run("brief", "a", cwd=repo).stdout
    assert brief_titles(out) == [f"architecture decision: arch/{base}.md", f"architecture decision, amends {base}: arch/{ttl}.md"]
    assert "Superseded by" not in out
    assert run("adrs", "--amended", cwd=repo).stdout.splitlines() == [f"{base}\t1\t1\t{ttl}\t"]
    assert "error:" not in run("validate", cwd=repo).stdout


@each_kind
def test_retire_points_a_record_at_the_spec_that_describes_it_now(repo, kind):
    run("spec", "keys", "--title", "Keys", cwd=repo)
    detail = record(repo, kind, "key-format", "--title", "Key format", "--areas", "backend")
    dropped = record(repo, kind, "dropped", "--title", "Dropped", "--areas", "backend")
    fix = record(repo, kind, "dropped-fix", "--title", "Fix", "--areas", "backend", "--amends", dropped)
    path = repo / f"docs/{kind.dir}/{detail}.md"
    assert "unknown spec: nope" in fails("retire", detail, "--into", "nope", cwd=repo)
    assert "status: proposed" in path.read_text()
    assert run("retire", detail, "--into", "keys", cwd=repo).stdout == f"retired {detail}\n"
    assert "status: retired" in path.read_text() and "into: [keys]" in path.read_text()
    run("retire", dropped, cwd=repo)
    assert "into:" not in (repo / f"docs/{kind.dir}/{dropped}.md").read_text()
    assert f"{detail} is retired, not in force" in fails("retire", detail, cwd=repo)
    assert "unknown architecture decision or business rule" in fails("retire", "nope", cwd=repo)
    (repo / f"docs/{kind.dir}/0001-old.md").write_text("# Old\n\n- Status: accepted\n")
    assert "has no frontmatter" in fails("retire", "0001-old", cwd=repo)
    assert f"{detail}\tretired\t" in run(*kind.listing, cwd=repo).stdout

    run("new", "a", "--title", "A", kind.flag, detail, dropped, cwd=repo)
    out = run("brief", "a", cwd=repo).stdout
    assert f"{kind.label}: {kind.dir}/{detail}.md (retired)\n\nRetired: a detail, now described in spec keys.\n" in out
    assert f"{kind.label}: {kind.dir}/{dropped}.md (retired)\n\nRetired: no longer in force.\n" in out
    assert fix not in out  # like a superseded record, a retired one isn't read with its amendments
    (repo / "src").mkdir()
    (repo / "src/keys.py").write_text(f"# {kind.cmd}: {detail}\n")
    out = run("validate", cwd=repo, check=False).stdout
    assert f"src/keys.py:1: cites {kind.cmd}: {detail}, retired: a detail, now described in spec keys" in out
    assert "status must be one of" not in out and "no longer exists" not in out
    (repo / "docs/specs/keys.md").unlink()
    assert f"warning: {path}: retired into spec keys, which no longer exists" in run("validate", cwd=repo, check=False).stdout


def test_retire_delete_removes_records_and_unlinks_them_from_what_is_live(repo):
    docs = repo / "docs"
    old = adr(repo, "old", "--title", "Old", "--areas", "backend")
    keep = adr(repo, "keep", "--title", "Keep", "--areas", "backend")
    fix = adr(repo, "old-fix", "--title", "Fix", "--amends", old)
    newer = adr(repo, "newer", "--title", "Newer", "--supersedes", old)  # any status goes: old is superseded now
    cap = record(repo, KINDS[1], "cap", "--title", "Cap")
    run("new", "live", "--title", "Live", "--arch", old, keep, "--rule", cap, cwd=repo)
    run("new", "shipped", "--title", "Shipped", "--arch", old, cwd=repo)
    (docs / "tasks/done/2026-01-01").mkdir(parents=True)
    (docs / "tasks/todo/shipped.md").rename(docs / "tasks/done/2026-01-01/shipped.md")
    run("spec", "s", "--title", "S", "--areas", "backend", "--arch", old, cwd=repo)
    for slug, task in (("q", "live"), ("qa", "shipped")):
        fill_question(Path(run("ask", slug, "--title", slug, "--task", task, "--arch", old, cwd=repo).stdout.strip()), answer="Yes." if slug == "qa" else "")
    run("answer", "qa", cwd=repo)
    for slug in ("io", "ic"):
        fill_idea(Path(run("idea", slug, "--title", slug, "--areas", "backend", "--arch", old, cwd=repo).stdout.strip()), outcome="Dropped." if slug == "ic" else "")
    run("close-idea", "ic", cwd=repo)
    (repo / "src").mkdir()
    (repo / "src/x.py").write_text(f"# adr: {old}\n")
    legacy = docs / "arch/2020-01-01-legacy.md"
    legacy.write_text(f"# Legacy\n\n- Status: superseded by {old}\n")  # no frontmatter to unlink it from: left as written
    live = {"task": docs / "tasks/todo/live.md", "spec": docs / "specs/s.md", "question": docs / "questions/open/q.md", "idea": docs / "ideas/open/io.md"}
    history = [docs / "tasks/done/2026-01-01/shipped.md", docs / "questions/answered/qa.md", docs / "ideas/closed/ic.md", legacy]
    before = {p: p.read_text() for p in [*live.values(), *history]}

    assert "unknown architecture decision or business rule: nope" in fails("retire", old, "nope", "--delete", cwd=repo)
    assert "not allowed with argument" in fails("retire", old, "--delete", "--into", "s", cwd=repo)
    assert (docs / f"arch/{old}.md").is_file() and {p: p.read_text() for p in before} == before

    out = run("retire", old, cap, "--delete", cwd=repo).stdout.splitlines()
    assert sorted(out) == sorted([f"unlinked {old}, {cap} from {live['task']}", *(f"unlinked {old} from {p}" for p in list(live.values())[1:]),
                                  f"unlinked {old} from {docs / f'arch/{fix}.md'}", f"unlinked {old} from {docs / f'arch/{newer}.md'}",
                                  f"deleted {docs / f'arch/{old}.md'}", f"deleted {docs / f'rules/{cap}.md'}",
                                  f"note: files outside the data root (a README, code) are not rewritten; `git grep -nF -e {cap}.md -e {old}.md` "
                                  "finds what still links to them"])
    assert not (docs / f"arch/{old}.md").exists() and not (docs / f"rules/{cap}.md").exists()
    assert f"arch: [{keep}]\nrules: []" in live["task"].read_text()
    assert "amends: []" in (docs / f"arch/{fix}.md").read_text() and "supersedes: []" in (docs / f"arch/{newer}.md").read_text()
    assert all(p.read_text() == before[p] for p in history)

    out = run("validate", cwd=repo).stdout
    assert "error:" not in out and f"src/x.py:1: cites adr: {old}, which doesn't exist" in out
    assert f"{old} (missing)" in run("show", "shipped", cwd=repo).stdout
    assert f"=== architecture decision: {old} (missing)" in run("brief", "shipped", cwd=repo).stdout
    run("context", "--area", "backend", cwd=repo)

    for p in live.values():
        p.write_text(p.read_text().replace("arch: [", f"arch: [{old}, ", 1))
    errors = [line for line in run("validate", cwd=repo, check=False).stdout.splitlines() if line.startswith("error:")]
    assert sorted(errors) == sorted(f"error: {p}: unknown architecture decision {old}" for p in live.values())

    assert run("retire", "2020-01-01-legacy", "--delete", cwd=repo).stdout.splitlines()[0] == f"deleted {legacy}"


def test_retire_delete_turns_links_to_the_deleted_files_into_their_text(repo, tmp_path):
    docs = repo / "docs"
    old, keep = adr(repo, "old", "--title", "Old"), adr(repo, "keep", "--title", "Keep")
    run("new", "shipped", "--title", "Shipped", cwd=repo)
    (docs / "tasks/done/2026-01-01").mkdir(parents=True)
    done = docs / "tasks/done/2026-01-01/shipped.md"
    (docs / "tasks/todo/shipped.md").rename(done)
    done.write_text(done.read_text() + f"Follows [the old ADR](../../../arch/{old}.md#decision) and [keep](../../../arch/{keep}.md); "
                    f"`[x](../../../arch/{old}.md)` is code.\n\n```\n[y](../../../arch/{old}.md)\n```\n")
    keep_path = docs / f"arch/{keep}.md"
    keep_path.write_text(keep_path.read_text() + f"\nAfter [Old]({old}.md) and ![its diagram]({old}.md).\n\nAn open [bracket.\n\nNot a link]({old}.md).\n")
    old_path = docs / f"arch/{old}.md"
    old_path.write_text(old_path.read_text() + f"\nSee [this record]({old}.md).\n")
    (docs / "goal.md").write_text(f"# Goal\n\nSee [the [old] one](arch/{old}.md).\n")
    (docs / ".drafts").mkdir()
    (docs / ".drafts/x.md").write_text(f"[old](../arch/{old}.md)\n")
    (repo / "README.md").write_text(f"[old](docs/arch/{old}.md)\n")
    before = {p: p.read_text() for p in (done, keep_path, docs / "goal.md", docs / ".drafts/x.md", repo / "README.md")}
    assert "unknown architecture decision or business rule: nope" in fails("retire", old, "nope", "--delete", cwd=repo)
    assert {p: p.read_text() for p in before} == before

    out = run("retire", old, "--delete", cwd=repo).stdout.splitlines()
    assert [line for line in out if line.startswith("rewrote")] == [f"rewrote links to {old} in {p}" for p in (docs / "goal.md", done, keep_path)]
    assert out[-1].startswith("note: files outside the data root (a README, code) are not rewritten")
    assert (f"Follows the old ADR and [keep](../../../arch/{keep}.md); `[x](../../../arch/{old}.md)` is code.\n\n```\n[y](../../../arch/{old}.md)\n```\n"
            in done.read_text())
    assert "\nAfter Old and its diagram.\n\nAn open [bracket.\n\nNot a link.\n" in keep_path.read_text()
    assert "See the [old] one.\n" in (docs / "goal.md").read_text()
    assert all(p.read_text() == before[p] for p in (repo / "README.md", docs / ".drafts/x.md"))
    assert "links that don't resolve" not in run("validate", cwd=repo, check=False).stdout

    run("init", "--local", tmp_path / "data", cwd=repo)  # outside any git repo: no note
    gone = adr(repo, "gone", "--title", "Gone")
    assert run("retire", gone, "--delete", cwd=repo).stdout == f"deleted {tmp_path / f'data/arch/{gone}.md'}\n"


def test_unlink_removes_an_amends_relation_from_both_sides(repo):
    base = adr(repo, "store", "--title", "Store")
    fix, other = adr(repo, "store-fix", "--title", "Fix", "--amends", base), adr(repo, "store-ttl", "--title", "TTL", "--amends", base)
    run("accept", base, fix, other, cwd=repo)
    run("new", "a", "--title", "A", "--arch", base, cwd=repo)
    assert f"warning: {base} has 2 amendments" in run("validate", cwd=repo).stdout
    (repo / "docs/arch/2020-01-01-legacy.md").write_text("# Legacy\n\n- Status: accepted\n")

    assert "unknown architecture decision or business rule: nope" in fails("unlink", "nope", "--amends", base, cwd=repo)
    assert "unknown architecture decision or business rule: nope" in fails("unlink", fix, "--amends", base, "nope", cwd=repo)
    assert "has no frontmatter" in fails("unlink", "2020-01-01-legacy", "--amends", base, cwd=repo)
    assert f"{fix} doesn't amend {other}" in fails("unlink", fix, "--amends", base, other, cwd=repo)
    assert f"amends: [{base}]" in (repo / f"docs/arch/{fix}.md").read_text()  # nothing written before the checks pass

    assert run("unlink", fix, "--amends", base, cwd=repo).stdout == f"{fix} no longer amends {base}\n"
    assert "amends: []" in (repo / f"docs/arch/{fix}.md").read_text()
    assert f"amended-by: [{other}]" in (repo / f"docs/arch/{base}.md").read_text()
    assert run("adrs", "--amended", cwd=repo).stdout.splitlines() == [f"{base}\t1\t1\t{other}\t"]
    assert fix not in run("brief", "a", cwd=repo).stdout
    assert "amendments" not in run("validate", cwd=repo).stdout


def test_set_changes_the_title_and_areas_of_a_record_or_spec(repo):
    a = adr(repo, "store", "--title", "Store", "--areas", "backend")
    path = repo / f"docs/arch/{a}.md"
    assert run("set", a, "--title", "Sessions live in Redis", cwd=repo).stdout == f"updated {a}\n"
    assert "title: Sessions live in Redis\n" in path.read_text() and "\n# Sessions live in Redis\n" in path.read_text()
    path.write_text(path.read_text().replace("# Sessions live in Redis\n", "# A heading of its own\n"))
    assert run("set", a, "--title", "Sessions survive restarts", cwd=repo).stdout == (
        f"updated {a}; left its heading `# A heading of its own` as it was, since it isn't the old title\n")
    assert "title: Sessions survive restarts\n" in path.read_text() and "\n# A heading of its own\n" in path.read_text()
    run("set", a, "--areas", "backend/auth", "--areas", "web", cwd=repo)
    assert "areas: [backend/auth, web]" in path.read_text() and "title: Sessions survive restarts" in path.read_text()

    rule = record(repo, KINDS[1], "cap", "--title", "Cap")
    run("set", rule, "--areas", "posting", cwd=repo)
    assert "areas: [posting]" in (repo / f"docs/rules/{rule}.md").read_text()
    spec = Path(run("spec", "keys", "--title", "Keys", cwd=repo).stdout.strip())
    run("set", "keys", "--title", "Key format", "--areas", "backend", cwd=repo)
    assert "title: Key format\nareas: [backend]" in spec.read_text() and "\n# Key format\n" in spec.read_text()

    assert "nothing to set" in fails("set", a, cwd=repo)
    assert "--title can't be empty" in fails("set", a, "--title", " ", cwd=repo)
    assert "unknown architecture decision, business rule, spec or task: nope" in fails("set", "nope", "--title", "X", cwd=repo)
    (repo / "docs/arch/2020-01-01-legacy.md").write_text("# Legacy\n\n- Status: accepted\n")
    assert "has no frontmatter" in fails("set", "2020-01-01-legacy", "--title", "X", cwd=repo)
    run("spec", a, "--title", "Same name", cwd=repo)
    assert f"{a} is both an architecture decision and a spec" in fails("set", a, "--title", "X", cwd=repo)


def test_set_title_updates_a_heading_with_code_in_it(repo):
    a = adr(repo, "store", "--title", "Use `redis` for sessions")
    run("set", a, "--title", "Use valkey for sessions", cwd=repo)
    assert "\n# Use valkey for sessions\n" in (repo / f"docs/arch/{a}.md").read_text()


def test_set_refuses_a_title_with_a_newline_and_strips_it(repo):
    a = adr(repo, "store", "--title", "Store")
    path = repo / f"docs/arch/{a}.md"
    before = path.read_text()
    assert "can't contain a newline" in fails("set", a, "--title", "A\nstatus: accepted", cwd=repo)
    assert path.read_text() == before
    run("set", a, "--title", "  Spaced  ", cwd=repo)
    assert "title: Spaced\n" in path.read_text() and "\n# Spaced\n" in path.read_text()


def test_set_areas_without_values_clears_them(repo):
    a = adr(repo, "store", "--title", "Store", "--areas", "backend")
    run("set", a, "--areas", cwd=repo)
    assert "areas: []" in (repo / f"docs/arch/{a}.md").read_text()
    assert "nothing to set" in fails("set", a, cwd=repo)


def test_tasks_carry_areas_and_set_replaces_them(repo):
    path = Path(run("new", "form", "--title", "Form", "--areas", "web/ui/forms", "backend/api", cwd=repo).stdout.strip())
    assert "title: Form\nareas: [web/ui/forms, backend/api]\n" in path.read_text()
    assert "\nareas: web/ui/forms, backend/api\n" in run("show", "form", cwd=repo).stdout
    run("new", "bare", "--title", "Bare", cwd=repo)
    assert "\nareas:\n" in run("show", "bare", cwd=repo).stdout
    assert run("set", "form", "--areas", "web/ui", cwd=repo).stdout == "updated form\n"
    assert "title: Form\nareas: [web/ui]\n" in path.read_text()
    before = path.read_text()
    assert "--title doesn't apply to a task" in fails("set", "form", "--title", "Forms", "--areas", "web", cwd=repo)
    assert path.read_text() == before


def test_set_takes_as_when_a_task_shares_a_spec_name(repo):
    spec = Path(run("spec", "export", "--title", "Export", "--areas", "cli", cwd=repo).stdout.strip())
    task = Path(run("new", "export", "--title", "Export", cwd=repo).stdout.strip())
    assert "export is both a spec and a task; pass --as spec|task" in fails("set", "export", "--areas", "web", cwd=repo)
    run("set", "export", "--as", "task", "--areas", "web", cwd=repo)
    assert "areas: [web]" in task.read_text() and "areas: [cli]" in spec.read_text()
    assert "unknown adr: export" in fails("set", "export", "--as", "adr", "--areas", "web", cwd=repo)
    run("set", "export", "--title", "Exports", cwd=repo)
    assert "title: Exports\n" in spec.read_text() and "title: Export\n" in task.read_text()
    assert "--title doesn't apply to a task" in fails("set", "export", "--as", "task", "--title", "X", cwd=repo)


def test_areas_counts_tasks_in_every_state(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("spec", "ui", "--title", "UI", "--areas", "web/ui", cwd=repo)
    for slug in ("shipped", "claimed", "planned"):
        run("new", slug, "--title", slug, "--areas", "web/ui", cwd=repo)
    run("new", "debt", "--title", "Debt", "--tech-debt", "--areas", "backend", cwd=repo)
    run("start", "shipped", "claimed", cwd=repo)
    run("done", "shipped", cwd=repo)
    assert states(repo)["shipped"].startswith("done/") and states(repo)["claimed"] == "in-progress"
    assert run("areas", cwd=repo).stdout == "1\tbackend\n4\tweb/ui\n"


def test_validate_warns_about_existing_areas_with_whitespace(repo):
    a = adr(repo, "store", "--title", "Store", "--areas", "backend")
    run("spec", "ui", "--title", "UI", "--areas", "web", cwd=repo)
    run("new", "form", "--title", "Form", "--areas", "web", cwd=repo)
    assert "has whitespace" not in run("validate", cwd=repo).stdout
    for path in (repo / f"docs/arch/{a}.md", repo / "docs/specs/ui.md", repo / "docs/tasks/todo/form.md"):
        path.write_text(path.read_text().replace("areas: [", "areas: [web ui, ", 1))
    out = run("validate", cwd=repo).stdout
    for name in (a, "ui", "form"):
        assert f"area 'web ui' has whitespace, which a review marker's `areas=` can't carry; replace it with `sdd set {name} --areas <area>...`" in out


def rewritten_after_delete(repo, body):
    """`body` appended to a spec, `OLD` standing for a link target to an ADR, as `retire --delete` of that ADR leaves it."""
    old = adr(repo, "old", "--title", "Old")
    spec = Path(run("spec", "notes", "--title", "Notes", cwd=repo).stdout.strip())
    with open(spec, "a", newline="") as f:
        f.write(body.replace("OLD", f"../arch/{old}.md"))
    run("retire", old, "--delete", cwd=repo)
    with open(spec, newline="") as f:
        return f.read().split("## Summary\n", 1)[1].replace(f"../arch/{old}.md", "OLD")


def test_retire_delete_rewrites_only_links_closed_where_they_end(repo):
    body = '\n[x](OLD "Old (v1)") and [y](OLD (v2)).\n\nAn arr](OLD and later (see below).\n'
    assert rewritten_after_delete(repo, body) == "\nx and y.\n\nAn arr](OLD and later (see below).\n"


def test_retire_delete_rewrites_nested_links_to_their_text(repo):
    assert rewritten_after_delete(repo, "\nSee [![diagram](OLD)](OLD).\n") == "\nSee diagram.\n"


def test_retire_delete_reads_a_label_with_code_in_it(repo):
    assert rewritten_after_delete(repo, "\nCall [`arr[`](OLD).\n") == "\nCall `arr[`.\n"


def test_retire_delete_ends_a_paragraph_at_a_whitespace_only_line(repo):
    body = "\nAn open [bracket.\n   \nNot a link](OLD).\n"
    assert rewritten_after_delete(repo, body) == "\nAn open [bracket.\n   \nNot a link.\n"


def test_retire_delete_reads_only_the_files_validate_checks(repo):
    old = adr(repo, "old", "--title", "Old")
    vendored = repo / "docs/node_modules/pkg/README.md"
    vendored.parent.mkdir(parents=True)
    vendored.write_text(f"[old](../../arch/{old}.md)\n")
    (repo / "docs/build").mkdir()
    (repo / "docs/build/bad.md").write_bytes(b"\xff\xfe not utf-8\n")
    run("retire", old, "--delete", cwd=repo)
    assert vendored.read_text() == f"[old](../../arch/{old}.md)\n"


def test_validate_median_brief_reuses_what_validate_loaded(repo):
    run("new", "big", "--title", "Big", cwd=repo)
    task = repo / "docs/tasks/todo/big.md"
    task.write_text(task.read_text() + "x" * 15_000 + "\n")
    (repo / "docs/tasks/todo/broken.md").write_text("no frontmatter\n")
    out = run("validate", cwd=repo, check=False).stdout
    assert "broken.md: missing frontmatter" in out and "warning: the median brief of the 1 live tasks" in out


def chain(repo, prefix, n, link):
    """`n` ADRs each changed by the next: `link` "superseded-by" or "amended-by" (the next then amends it). Longer than
    Python's recursion limit, so following it must not recurse."""
    names = [f"2020-01-01-{prefix}{i}" for i in range(n)]
    for i, name in enumerate(names):
        status = "superseded" if link == "superseded-by" and i + 1 < n else "accepted"
        fields = f"{link}: [{names[i + 1]}]\n" if i + 1 < n else ""
        fields += f"amends: [{names[i - 1]}]\n" if link == "amended-by" and i else ""
        (repo / f"docs/arch/{name}.md").write_text(f"---\ntitle: {prefix}{i}\nstatus: {status}\ndate: 2020-01-01\nareas: [x]\n{fields}---\n\n"
                                                   f"# {prefix}{i}\n\n## Alternatives considered\n\nNone.\n\n## Review checks\n\n- Check {prefix}{i}.\n")
    return names


def test_long_chains_of_changed_records_render(repo):
    superseded, amended = chain(repo, "s", 1200, "superseded-by"), chain(repo, "a", 1200, "amended-by")
    run("new", "deep", "--title", "Deep", "--arch", superseded[0], amended[0], cwd=repo)
    checks = run("checks", "--task", "deep", cwd=repo).stdout
    assert "Check s1199." in checks and "Check s0." not in checks and "Check a0." in checks and "Check a1199." in checks
    path = Path(run("brief", "deep", cwd=repo).stdout.rstrip().rsplit(" ", 1)[1])
    try:
        assert f"supersedes {superseded[1198]}: arch/{superseded[1199]}.md" in path.read_text()
    finally:
        path.unlink()
    assert f"\tadr\t{superseded[1199]}" in run("cost", "--top", "3000", cwd=repo).stdout
    assert f"{amended[0]} has 1199 amendments" in run("validate", cwd=repo).stdout


def test_a_superseded_record_left_without_successor_is_a_pointer(repo):
    base = adr(repo, "store", "--title", "Store")
    path = repo / f"docs/arch/{base}.md"
    path.write_text(path.read_text().replace("## Decision\n", "## Decision\n\nKeep it in memory.\n"))
    fix = adr(repo, "store-fix", "--title", "Fix", "--amends", base)
    newer = adr(repo, "store-redis", "--title", "Redis", "--supersedes", base)
    run("new", "a", "--title", "A", "--arch", base, cwd=repo)
    out = run("retire", newer, "--delete", cwd=repo).stdout
    assert f"{path}: superseded with no successor left, so it is no longer in force\n" in out
    out = run("brief", "a", cwd=repo).stdout
    assert f"=== architecture decision: arch/{base}.md (superseded)\n\nSuperseded, with no successor: no longer in force.\n" in out
    assert "Keep it in memory." not in out and fix not in out


def test_retire_delete_leaves_escaped_brackets_alone(repo):
    body = "\nLiteral \\[x\\](OLD) and [a \\] b](OLD).\n"
    assert rewritten_after_delete(repo, body) == "\nLiteral \\[x\\](OLD) and a \\] b.\n"
    assert "links that don't resolve" not in run("validate", cwd=repo, check=False).stdout


@pytest.mark.parametrize("area", ["backend, web", "", " ", "x]", "[x", "a\nb", "web ui", "web\tui"])
def test_areas_that_would_corrupt_the_list_or_a_review_marker_are_refused(repo, area):
    a = adr(repo, "store", "--title", "Store", "--areas", "backend")
    path = repo / f"docs/arch/{a}.md"
    idea = Path(run("idea", "seen", "--title", "Seen", "--areas", "backend", cwd=repo).stdout.strip())
    before = path.read_text(), idea.read_text()
    assert "invalid area" in fails("set", a, "--areas", "web", area, cwd=repo)
    for cmd in (["adr", "other", "--title", "O"], ["rule", "other", "--title", "O"], ["spec", "other", "--title", "O"],
                ["new", "other", "--title", "O"], ["idea", "other", "--title", "O"], ["link", "seen"]):
        assert "invalid area" in fails(*cmd, "--areas", area, cwd=repo)
    assert (path.read_text(), idea.read_text()) == before
    assert not list((repo / "docs").rglob("*other*"))


def test_validate_checks_the_links_of_the_project_docs(repo):
    fill_doc(Path(run("doc", "new", "goal", cwd=repo).stdout.strip()), filler="See [gone](arch/gone.md).")
    assert f"warning: {repo / 'docs/goal.md'}: links that don't resolve: arch/gone.md" in run("validate", cwd=repo).stdout


def test_retired_rules_are_not_in_force(repo):
    rule = record(repo, KINDS[1], "cap", "--title", "Cap", "--areas", "posting")
    run("retire", rule, cwd=repo)
    assert run("rules", cwd=repo).stdout == ""
    assert run("rules", "--all", cwd=repo).stdout.startswith(f"{rule}\tretired\t")
    assert rule not in run("context", "--area", "posting", cwd=repo).stdout


def test_validate_warns_when_a_feature_spec_outlives_its_tasks(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("spec", "export", "--title", "Export", "--areas", "cli", "--feature", cwd=repo)
    run("spec", "cli", "--title", "CLI", "--areas", "cli", cwd=repo)
    run("spec", "unplanned", "--title", "Unplanned", "--areas", "cli", "--feature", cwd=repo)
    for slug in ("a", "b"):
        run("new", slug, "--title", slug.upper(), "--spec", "export", "cli", cwd=repo)
        run("start", slug, cwd=repo)
    run("done", "a", cwd=repo)
    assert "tasks are all done" not in run("validate", cwd=repo).stdout
    run("done", "b", cwd=repo)
    out = run("validate", cwd=repo).stdout
    assert (f"warning: {tmp_path / 'data/specs/export.md'}: a feature spec whose tasks are all done; move what lasts to component specs, "
            "ADRs and rules, then delete it (maintenance.md)") in out
    assert out.count("tasks are all done") == 1


def test_a_deleted_feature_spec_is_history_for_done_tasks_and_closed_ideas(repo, tmp_path):
    data = tmp_path / "data"
    run("init", "--local", data, cwd=repo)
    run("spec", "export", "--title", "Export", "--areas", "cli", "--feature", cwd=repo)
    run("new", "a", "--title", "A", "--spec", "export", cwd=repo)
    run("new", "b", "--title", "B", "--spec", "export", cwd=repo)
    fill_idea(Path(run("idea", "csv", "--title", "CSV", "--areas", "cli", cwd=repo).stdout.strip()), outcome="Planned as export.")
    run("close-idea", "csv", "--into", "export", "a", cwd=repo)
    run("start", "a", cwd=repo)
    run("done", "a", cwd=repo)
    (data / "specs/export.md").unlink()

    out = run("validate", cwd=repo, check=False).stdout
    assert [line for line in out.splitlines() if line.startswith("error:")] == [f"error: {data / 'tasks/todo/b.md'}: unknown spec export"]
    run("rm", "b", cwd=repo)
    run("validate", cwd=repo)
    assert "specs:\n  export (missing)" in run("show", "a", cwd=repo).stdout
    assert "=== spec: export (missing)" in run("brief", "a", cwd=repo).stdout
    assert "  csv\tclosed\tCSV" in run("context", "--area", "cli", cwd=repo).stdout


@each_kind
def test_validate_warns_about_edits_to_accepted_record_bodies(shared, kind):
    a = record(shared, kind, "fixed", "--title", "Fixed", "--areas", "x")
    path = shared / f"docs/{kind.dir}/{a}.md"
    path.write_text(path.read_text().replace("status: proposed", "status: accepted")
                    .replace("## Alternatives considered\n", "## Alternatives considered\n\nnone really\n")
                    .replace("## Rule\n", "## Rule\n\nA user posts at most 3 pictures a day.\n"))
    commit_all(shared, "accept")
    git("push", "-q", cwd=shared)
    assert "body changed" not in run("validate", cwd=shared).stdout

    path.write_text(path.read_text() + "\n## Errata\n\n- 2026-10-30: the variable is TURNOS_ENV.\n")
    path.write_text(path.read_text().replace("areas: [x]", "areas: [x, y]"))
    path.write_text(path.read_text() + "\n## Review checks\n\n- The variable is read once at startup.\n")
    assert "body changed" not in run("validate", cwd=shared).stdout

    path.write_text(path.read_text().replace(f"## {kind.frozen}\n", f"## {kind.frozen}\n\nchanged my mind\n"))
    assert f"warning: {path}: body changed since origin/main; changing an accepted {kind.label} is the user's call" in run("validate", cwd=shared).stdout


@each_kind
def test_validate_lets_accepted_records_point_links_where_their_files_moved(shared, kind):
    a = record(shared, kind, "linked", "--title", "Linked", "--areas", "x")
    path = shared / f"docs/{kind.dir}/{a}.md"
    path.write_text(path.read_text().replace("status: proposed", "status: accepted")
                    .replace("## Alternatives considered\n", "## Alternatives considered\n\nnone really\n")
                    .replace("## Rule\n", "## Rule\n\nA user posts at most 3 pictures a day.\n")
                    .replace(f"## {kind.frozen}\n", f"## {kind.frozen}\n\nAs the [question](../questions/open/q.md) and the [docs](https://example.com/a) say, and `call[a](b)`.\n"))
    commit_all(shared, "accept")
    git("push", "-q", cwd=shared)

    path.write_text(path.read_text().replace("../questions/open/q.md", "../questions/answered/q.md"))
    assert "body changed" not in run("validate", cwd=shared).stdout

    path.write_text(path.read_text().replace("[question]", "[answer]"))
    assert "body changed since origin/main" in run("validate", cwd=shared).stdout
    path.write_text(path.read_text().replace("[answer]", "[question]").replace("`call[a](b)`", "`call[a](c)`"))
    assert "body changed since origin/main" in run("validate", cwd=shared).stdout
    path.write_text(path.read_text().replace("`call[a](c)`", "`call[a](b)`").replace("example.com/a", "example.com/b"))
    assert "body changed since origin/main" in run("validate", cwd=shared).stdout


def test_validate_reads_no_links_in_code(repo, tmp_path):
    data = tmp_path / "data"
    run("init", "--local", data, cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    task = data / "tasks/todo/a.md"
    task.write_text(task.read_text() + "Call `Invoke[Req](ctx, cred)` or\n\n```go\nm[k](x)\n```\n\nsee [gone](../../gone.md).\n")
    assert "links that don't resolve: ../../gone.md\n" in run("validate", cwd=repo).stdout


# --- business rules ------------------------------------------------------------------------


def fill_rule(repo, name, text="A user posts at most 3 pictures a day."):
    path = repo / f"docs/rules/{name}.md"
    path.write_text(path.read_text().replace("## Rule\n", f"## Rule\n\n{text}\n"))
    return path


def test_rules_link_like_adrs_and_reach_workers(repo):
    cap = record(repo, KINDS[1], "cap", "--title", "At most 3 pictures a day", "--areas", "posting")
    path = fill_rule(repo, cap)
    path.write_text(path.read_text() + "\n## Review checks\n\n- Every path that creates a post goes through the cap.\n")
    run("new", "upload", "--title", "Upload", "--rule", cap, cwd=repo)
    assert f"rules: [{cap}]" in (repo / "docs/tasks/todo/upload.md").read_text()
    assert "unknown business rule" in fails("new", "x", "--title", "X", "--rule", "nope", cwd=repo)
    assert "unknown business rule" in fails("new", "x", "--title", "X", "--rule", adr(repo, "a", "--title", "A"), cwd=repo)

    out = run("brief", "upload", cwd=repo).stdout
    assert f"rules:\n  {path}" in out and f"=== business rule: rules/{cap}.md" in out
    assert out.rstrip().endswith(f"{cap}\tposting\tAt most 3 pictures a day\n  - Every path that creates a post goes through the cap.")

    run("new", "scheduler", "--title", "Scheduler", cwd=repo)
    run("ask", "q", "--title", "Q", "--task", "scheduler", cwd=repo)
    fill_idea(Path(run("idea", "auto", "--title", "Auto-post", "--areas", "scheduler", cwd=repo).stdout.strip()))
    run("spec", "auto", "--title", "Auto-post", "--areas", "scheduler", "--feature", cwd=repo)
    for slug, as_ in (("scheduler", "task"), ("q", "question"), ("auto", "idea"), ("auto", "spec")):
        run("link", slug, "--as", as_, "--rule", cap, cwd=repo)
    for f in ("tasks/todo/scheduler.md", "questions/open/q.md", "ideas/open/auto.md", "specs/auto.md"):
        assert f"rules: [{cap}]" in (repo / "docs" / f).read_text(), f
    assert "doesn't apply to a rule" in fails("link", cap, "--rule", cap, cwd=repo)
    assert "q\topen\tQ" in run("questions", "--rule", cap, cwd=repo).stdout
    assert run("checks", "--task", "scheduler", cwd=repo).stdout.startswith(f"{cap}\tposting\t")


def test_context_lists_business_rules_from_any_area(repo):
    cap = record(repo, KINDS[1], "cap", "--title", "At most 3 pictures a day", "--areas", "posting")
    fill_rule(repo, cap)
    other = record(repo, KINDS[1], "names", "--title", "Display names are unique", "--areas", "accounts")
    run("new", "upload", "--title", "Upload", "--rule", cap, cwd=repo)
    (repo / "src").mkdir()
    (repo / "src/posts.py").write_text(f"def create(): ...  # at most 3 a day (rule: {cap})\n")

    out = run("context", "--area", "scheduler", cwd=repo).stdout
    assert f"other business rules (a feature in any area may have to respect them):\n  {cap}\t" in out
    assert f"  {other}\t" in out.split("other business rules")[1]

    out = run("context", "--path", "src", cwd=repo).stdout
    matching = out.split("matching business rules:")[1].split("other business rules")[0]
    assert f"  {cap}\tproposed\t1 refs\tAt most 3 pictures a day (cited in the code)" in matching
    assert "  upload\ttodo\tUpload" in out.split("tasks referencing")[1]

    five = record(repo, KINDS[1], "cap-five", "--title", "At most 5 pictures a day", "--areas", "posting", "--supersedes", cap)
    matching = run("context", "--path", "src", cwd=repo).stdout.split("matching business rules:")[1].split("other business rules")[0]
    assert f"  {cap}\tsuperseded\t1 refs\tAt most 3 pictures a day (superseded-by {five}) (cited in the code)" in matching

    for i in range(15):
        record(repo, KINDS[1], f"r{i}", "--title", f"R{i}", "--areas", "billing")
    out = run("context", "--area", "posting", cwd=repo).stdout
    assert f"  {five}\t" in out.split("matching business rules:")[1].split("other business rules")[0]
    assert "  16 more, by area (`sdd rules --area <area>`): accounts 1, billing 15" in out


def test_validate_checks_rules_and_the_code_citing_records(repo):
    cap = record(repo, KINDS[1], "cap", "--title", "Cap", "--areas", "posting")
    assert "empty `## Rule` section" in run("validate", cwd=repo).stdout
    path = repo / f"docs/rules/{cap}.md"
    path.write_text(path.read_text().replace("status: proposed", "status: accepted"))
    assert f"error: {path}: empty `## Rule` section" in run("validate", cwd=repo, check=False).stdout
    fill_rule(repo, cap)
    new = record(repo, KINDS[1], "cap-five", "--title", "Cap of five", "--areas", "posting", "--supersedes", cap)
    fill_rule(repo, new, "A user posts at most 5 pictures a day.")

    (repo / "src").mkdir()
    (repo / "src/posts.py").write_text(f"# rule: {cap}\n# rule: 2020-01-01-gone\n# adr: {new}\n")
    (repo / "docs/notes.md").write_text("# rule: 2020-01-01-in-the-data-root\n")
    (repo / "src/cache.pyc").write_bytes(b"\0\0rule: 2020-01-01-in-a-binary\n")
    out = run("validate", cwd=repo).stdout
    assert f"src/posts.py:1: cites rule: {cap}, superseded by {new}" in out
    assert "src/posts.py:2: cites rule: 2020-01-01-gone, which doesn't exist" in out
    assert f"src/posts.py:3: cites adr: {new}, which is a business rule; cite it as `rule: {new}`" in out
    assert "in-the-data-root" not in out and "in-a-binary" not in out

    (repo / "docs/tasks/todo/t.md").write_text("---\ntitle: T\nafter: []\narch: []\nrules: [ghost]\n---\n")
    (repo / "docs/tasks/todo/u.md").write_text(f"---\ntitle: U\nafter: []\narch: [{cap}]\nrules: []\n---\n")
    (repo / "docs/arch").mkdir(exist_ok=True)
    (repo / f"docs/arch/{new}.md").write_text((repo / f"docs/rules/{new}.md").read_text())
    out = run("validate", cwd=repo, check=False).stdout
    assert "unknown business rule ghost" in out and "names are unique across ADRs and business rules" in out
    assert f"u.md: unknown architecture decision {cap}" in out


def test_validate_warns_about_empty_feature_specs(repo):
    path = Path(run("spec", "export", "--title", "Export", "--areas", "cli", "--feature", cwd=repo).stdout.strip())
    out = run("validate", cwd=repo).stdout
    assert "empty `## Goal` section" in out and "empty `## How it works` section" in out
    path.write_text(path.read_text().replace("## Goal\n", "## Goal\n\nG\n").replace("## How it works\n", "## How it works\n\nH\n"))
    assert "empty `## Goal`" not in run("validate", cwd=repo).stdout


def write_spec(repo, slug, body, areas="auth"):
    path = Path(run("spec", slug, "--title", slug.capitalize(), "--areas", areas, cwd=repo).stdout.strip())
    path.write_text(path.read_text().split("\n# ")[0] + "\n" + body)
    return path


def test_uses_links_a_spec_a_task_only_relies_on(repo):
    perms = write_spec(repo, "perms", "# Perms\n\nIntro line.\n\n## Summary\n\nWho may do what.\n\n## Model\n\nRoles and grants.\n\n"
                                      "## Review checks\n\n- Every grant is audited.\n")
    other = write_spec(repo, "other", "# Other\n\nOther intro.\n\n## Model\n\nDetails.\n", areas="billing")
    grants = adr(repo, "grants", "--title", "Grants", "--areas", "auth")
    add_check(repo, grants, "Grants are stored centrally.")
    run("new", "a", "--title", "A", "--uses", "perms", "other", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    assert "uses: [perms, other]" in (repo / "docs/tasks/todo/a.md").read_text() and "uses:" not in (repo / "docs/tasks/todo/b.md").read_text()
    assert "unknown spec: nope" in fails("new", "c", "--title", "C", "--uses", "nope", cwd=repo)
    assert "\nuses:" not in run("show", "b", cwd=repo).stdout
    run("link", "b", "--uses", "perms", cwd=repo)
    assert "uses: [perms]" in (repo / "docs/tasks/todo/b.md").read_text()
    assert "unknown spec: nope" in fails("link", "b", "--uses", "nope", cwd=repo)
    assert f"uses:\n  {perms}\n  {other}\n" in run("show", "a", cwd=repo).stdout
    run("new", "both", "--title", "Both", "--spec", "perms", "--uses", "perms", cwd=repo)

    out = run("brief", "a", cwd=repo).stdout
    assert "=== spec (uses): specs/perms.md (summary only: --full)\n\n## Summary\n\nWho may do what.\n\n===" in out
    assert "=== spec (uses): specs/other.md (summary only: --full)\n\n# Other\n\nOther intro.\n\n===" in out
    assert "Roles and grants." not in out and "Details." not in out
    # Neither the spec's checks nor those of its areas come with it.
    assert "Every grant is audited." not in out and "Grants are stored centrally." not in out
    checks = run("checks", "--task", "a", cwd=repo).stdout
    assert "Every grant is audited." not in checks and "Grants are stored centrally." not in checks
    full = run("brief", "a", "--full", cwd=repo).stdout
    assert "=== spec (uses): specs/perms.md\n\n" in full and "Roles and grants." in full and "Details." in full

    both = run("brief", "both", cwd=repo).stdout
    assert [line for line in both.splitlines() if line.startswith("=== spec")] == ["=== spec: specs/perms.md"]
    assert "Roles and grants." in both and "Every grant is audited." in run("checks", "--task", "both", cwd=repo).stdout

    assert "  a\ttodo\tA" in run("context", "--area", "auth", cwd=repo).stdout.split("tasks referencing")[1]


def test_validate_checks_uses_links_and_summaries(repo, tmp_path):
    data = tmp_path / "data"
    run("init", "--local", data, cwd=repo)
    perms = Path(run("spec", "perms", "--title", "Perms", "--areas", "auth", cwd=repo).stdout.strip())
    run("spec", "export", "--title", "Export", "--areas", "cli", "--feature", cwd=repo)
    run("spec", "plain", "--title", "Plain", "--areas", "cli", cwd=repo)
    run("new", "a", "--title", "A", "--uses", "perms", cwd=repo)
    run("new", "f1", "--title", "F1", "--spec", "export", cwd=repo)
    run("new", "f2", "--title", "F2", "--uses", "export", cwd=repo)
    out = run("validate", cwd=repo).stdout
    assert f"warning: {perms}: live tasks use it (`uses:`) but it has no `## Summary`" in out
    assert "export.md: live tasks use it" in out  # a feature spec used by a task needs one too
    assert "plain.md: live tasks use it" not in out

    perms.write_text(perms.read_text().replace("## Summary\n", "## Summary\n\nWho may do what.\n"))
    assert f"{perms}: live tasks use it" not in run("validate", cwd=repo).stdout
    perms.write_text(perms.read_text().replace("Who may do what.\n", "line\n" * 16))
    assert f"warning: {perms}: `## Summary` over 15 lines" in run("validate", cwd=repo).stdout

    for slug in ("f1", "f2"):
        run("start", slug, cwd=repo)
    run("done", "f1", cwd=repo)
    assert "tasks are all done" not in run("validate", cwd=repo).stdout  # f2 still uses it
    run("done", "f2", cwd=repo)
    assert "export.md: a feature spec whose tasks are all done" in run("validate", cwd=repo).stdout

    (data / "tasks/todo/a.md").write_text((data / "tasks/todo/a.md").read_text().replace("uses: [perms]", "uses: [perms, ghost]"))
    done = next((data / "tasks/done").glob("*/f2.md"))
    done.write_text(done.read_text().replace("uses: [export]", "uses: [export, gone]"))
    errors = [line for line in run("validate", cwd=repo, check=False).stdout.splitlines() if line.startswith("error:")]
    assert errors == [f"error: {data / 'tasks/todo/a.md'}: unknown spec ghost"]


def toc_sizes(out):
    """{part title: bytes} from a brief's table of contents."""
    lines = out.split("\n\n")[0].splitlines()[1:]
    return {line[10:]: int(line[:8]) for line in lines}


def test_cost_ranks_docs_by_what_they_add_to_the_live_briefs(repo):
    base = adr(repo, "store", "--title", "Store", "--areas", "backend")
    path = repo / f"docs/arch/{base}.md"
    path.write_text(path.read_text().replace("## Context\n", "## Context\n\n" + "Background. " * 50 + "\n").replace("## Decision\n", "## Decision\n\nRedis.\n"))
    keys = adr(repo, "store-keys", "--title", "Keys", "--areas", "backend", "--amends", base)
    write_spec(repo, "perms", "# Perms\n\n## Summary\n\nWho may do what.\n\n## Model\n\n" + "Roles. " * 100 + "\n")
    run("new", "t1", "--title", "T1", "--arch", base, "--spec", "perms", cwd=repo)
    run("new", "t2", "--title", "T2", "--arch", base, "--uses", "perms", cwd=repo)
    run("new", "t3", "--title", "T3", "--uses", "perms", cwd=repo)
    run("new", "shipped", "--title", "Shipped", "--arch", base, "--spec", "perms", cwd=repo)
    (repo / "docs/tasks/done/2026-01-01").mkdir(parents=True)
    (repo / "docs/tasks/todo/shipped.md").rename(repo / "docs/tasks/done/2026-01-01/shipped.md")

    toc = {slug: toc_sizes(run("brief", slug, cwd=repo).stdout) for slug in ("t1", "t2", "t3")}
    sizes = {slug: sum(t.values()) for slug, t in toc.items()}
    adr_bytes = toc["t1"][f"architecture decision: arch/{base}.md (without Context, Alternatives considered, Consequences: --full)"]
    keys_bytes = toc["t1"][f"architecture decision, amends {base}: arch/{keys}.md (without Context, Alternatives considered, Consequences: --full)"]
    whole, part = toc["t1"]["spec: specs/perms.md"], toc["t2"]["spec (uses): specs/perms.md (summary only: --full)"]
    ordered = sorted(sizes.values())
    largest = max(sizes, key=lambda s: sizes[s])

    out = run("cost", cwd=repo).stdout.splitlines()
    assert out[0] == f"3 live tasks, brief bytes: median {ordered[1]}, 90th percentile {ordered[2]}, largest {sizes[largest]} ({largest})"
    rows = sorted([[whole + 2 * part, whole, 3, "spec", "perms"], [2 * adr_bytes, adr_bytes, 2, "adr", base], [2 * keys_bytes, keys_bytes, 2, "adr", keys]],
                  key=lambda r: (-r[0], r[4]))
    assert out[1:] == ["\t".join(map(str, r)) for r in rows]
    assert run("cost", "--top", "1", cwd=repo).stdout.splitlines()[1:] == out[1:2]
    assert [line.split("\t")[4] for line in run("cost", "--area", "auth", cwd=repo).stdout.splitlines()[1:]] == ["perms"]


def test_validate_warns_when_the_median_brief_is_long(repo):
    run("new", "big", "--title", "Big", cwd=repo)
    task = repo / "docs/tasks/todo/big.md"
    task.write_text(task.read_text() + "x" * 15_000 + "\n")
    size = sum(toc_sizes(run("brief", "big", cwd=repo).stdout).values())
    assert (f"warning: the median brief of the 1 live tasks is {size} bytes, over half of the 28000 a tool prints in full: "
            "`sdd cost` shows the docs that cost the most to read (maintenance.md)") in run("validate", cwd=repo).stdout
    for slug in ("s1", "s2"):
        run("new", slug, "--title", slug, cwd=repo)
    assert "median brief" not in run("validate", cwd=repo).stdout


def test_validate_warns_when_agent_section_is_outdated(repo):
    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text().replace("When planning a feature", "When planning a thing"))
    assert "section is from an older version" in run("validate", cwd=repo).stdout
    run("init", cwd=repo)
    assert "older version" not in run("validate", cwd=repo).stdout


# --- project docs --------------------------------------------------------------------------


def fill_doc(path, filler="Something."):
    """Replaces every template comment with text, so each section has content."""
    import re
    path.write_text(re.sub(r"<!--.*?-->", filler, path.read_text(), flags=re.S))


def test_doc_templates_are_drafts_until_filled(repo):
    assert run("doc", "list", cwd=repo).stdout == f"goal\tmissing\t{repo / 'docs/goal.md'}\nprinciples\tmissing\t{repo / 'docs/principles.md'}\n"
    assert "no goal.md" in run("validate", cwd=repo).stdout

    path = Path(run("doc", "new", "goal", cwd=repo).stdout.strip())
    assert "already exists" in fails("doc", "new", "goal", cwd=repo)
    assert "needs a name" in fails("doc", "new", cwd=repo)
    out = run("doc", "check", cwd=repo, check=False)
    assert out.returncode == 1
    assert "still has template guidance comments" in out.stdout and "empty `## Problem` section" in out.stdout
    assert run("validate", cwd=repo, check=False).returncode == 1

    fill_doc(path)
    assert run("doc", "check", cwd=repo).stdout == "goal: ok\nprinciples: missing\n"
    assert run("validate", cwd=repo).returncode == 0

    path.write_text(path.read_text() + "filler\n" * 60)
    assert "over the 60-line limit" in run("doc", "check", cwd=repo, check=False).stdout
    run("doc", "new", "goal", "--force", cwd=repo)
    assert "<!--" in path.read_text()


def test_doc_check_reports_missing_sections(repo):
    path = Path(run("doc", "new", "principles", cwd=repo).stdout.strip())
    fill_doc(path)
    path.write_text(path.read_text().replace("## Quality\n", "## Speed\n"))
    assert "missing `## Quality` section" in run("doc", "check", cwd=repo, check=False).stdout


# --- claims against a remote ---------------------------------------------------------------


def test_claim_is_a_branch_on_main_and_only_one_wins(shared, tmp_path):
    bare = tmp_path / "remote.git"
    assert run("start", "a", "--no-pr", cwd=shared).stdout == "pushed claim/a\n"
    assert "claim/a" in remote_branches(bare)
    assert states(shared)["a"] == "todo"  # the checkout is untouched until main is pulled
    assert git("status", "--porcelain", cwd=shared) == ""

    other = tmp_path / "other"  # another claimant: the same checkout trying again picks up its own claim
    git("worktree", "add", "-q", "--detach", str(other), "HEAD", cwd=shared)
    assert "could not push claim/a" in fails("start", "a", "--no-pr", cwd=other)
    assert run("start", "a", "--no-pr", cwd=shared).stdout == "pushed claim/a (the claim this checkout pushed earlier)\n"
    assert "waiting on: a" in fails("start", "b", "--no-pr", cwd=shared)

    git("fetch", "-q", "origin", cwd=shared)
    git("merge", "-q", "--ff-only", "origin/claim/a", cwd=shared)
    git("push", "-q", cwd=shared)
    assert "claimed: " in run("show", "a", cwd=shared).stdout
    assert "already claimed" in fails("start", "a", "--no-pr", cwd=other)
    assert run("list", "in-progress", cwd=shared).stdout.startswith("a\tin-progress\tA\t20")


def test_start_claims_a_batch_atomically(shared, tmp_path):
    bare = tmp_path / "remote.git"
    run("new", "c", "--title", "C", cwd=shared)
    commit_all(shared, "plan c")
    git("push", "-q", cwd=shared)

    # b waits on a, so a batch naming b refuses without claiming a.
    assert "b is waiting on: a" in fails("start", "a", "b", "--no-pr", cwd=shared)
    assert "claim/a-and-1-more" not in remote_branches(bare)

    assert run("start", "a", "c", "a", "--no-pr", cwd=shared).stdout == "pushed claim/a-and-1-more\n"
    assert git("log", "-1", "--format=%s", "claim/a-and-1-more", cwd=bare) == "Claim tasks a, c"
    git("fetch", "-q", "origin", cwd=shared)
    git("merge", "-q", "--ff-only", "origin/claim/a-and-1-more", cwd=shared)
    assert states(shared) == {"a": "in-progress", "b": "todo", "c": "in-progress"}
    assert "claimed: " in run("show", "a", cwd=shared).stdout
    assert "claimed: " in run("show", "c", cwd=shared).stdout

    local = init_repo(tmp_path / "local")
    run("init", "--local", tmp_path / "local-data", cwd=local)
    for slug, after in (("x", []), ("y", ["x"]), ("z", [])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=local)
    assert "y is waiting on: x" in fails("start", "x", "y", cwd=local)
    assert states(local) == {"x": "todo", "y": "todo", "z": "todo"}
    assert run("start", "x", "z", cwd=local).stdout == "claimed x\nclaimed z\n"
    assert states(local) == {"x": "in-progress", "y": "todo", "z": "in-progress"}
    assert "claimed: " in run("show", "x", cwd=local).stdout
    assert "claimed: " in run("show", "z", cwd=local).stdout


def test_a_claim_made_by_a_runs_agent_names_the_run_after_its_unique_part(tmp_path, monkeypatch):
    local = init_repo(tmp_path / "local")
    run("init", "--local", tmp_path / "local-data", cwd=local)
    for slug in ("x", "y"):
        run("new", slug, "--title", slug.upper(), cwd=local)
    monkeypatch.setenv("SDD_RUN", "laptop:all-4")
    run("start", "x", cwd=local)
    monkeypatch.delenv("SDD_RUN")
    run("start", "y", cwd=local)
    stamp = lambda slug: next(line for line in run("show", slug, cwd=local).stdout.splitlines() if line.startswith("claimed: "))
    assert re.fullmatch(r"claimed: \S+ [0-9a-f]{6} run=laptop:all-4", stamp("x"))
    assert re.fullmatch(r"claimed: \S+ [0-9a-f]{6}", stamp("y"))


def test_stale_fails_when_behind_main_or_dirty(shared, tmp_path):
    assert run("stale", cwd=shared).stdout == "up to date with origin/main\n"

    run("new", "c", "--title", "C", cwd=shared)
    out = run("stale", cwd=shared, check=False)
    assert out.returncode == 1 and "uncommitted changes under docs" in out.stdout
    commit_all(shared, "plan c")
    git("push", "-q", cwd=shared)

    other = tmp_path / "other"
    git("clone", "-q", str(tmp_path / "remote.git"), str(other), cwd=tmp_path)
    git("config", "user.email", "x@example.com", cwd=other)
    git("config", "user.name", "X", cwd=other)
    git("reset", "-q", "--hard", "HEAD~1", cwd=other)
    out = run("stale", cwd=other, check=False)
    assert out.returncode == 1 and "behind origin/main by 1 commits" in out.stdout


def other_clone(tmp_path, name="other"):
    other = tmp_path / name
    git("clone", "-q", str(tmp_path / "remote.git"), str(other), cwd=tmp_path)
    git("config", "user.email", "x@example.com", cwd=other)
    git("config", "user.name", "X", cwd=other)
    return other


def test_stale_fix_drops_only_the_changes_that_match_main(shared, tmp_path):
    # Someone else plans c, edits a and removes b, and ships it.
    other = other_clone(tmp_path)
    run("new", "c", "--title", "C", cwd=other)
    (other / "docs/tasks/todo/a.md").write_text((other / "docs/tasks/todo/a.md").read_text() + "\nAdded on main.\n")
    run("rm", "b", cwd=other)
    commit_all(other, "plan c")
    git("push", "-q", cwd=other)
    # The same changes sit uncommitted here, as when work is shipped from a worktree, plus a real one.
    for name in ("a", "c"):
        (shared / "docs/tasks/todo" / f"{name}.md").write_text((other / "docs/tasks/todo" / f"{name}.md").read_text())
    (shared / "docs/tasks/todo/b.md").unlink()
    run("new", "d", "--title", "D", cwd=shared)

    out = run("stale", "--fix", cwd=shared, check=False)
    assert out.returncode == 1
    assert "dropped docs/tasks/todo/a.md: same as origin/main" in out.stdout
    assert "dropped docs/tasks/todo/c.md: same as origin/main" in out.stdout
    assert "dropped docs/tasks/todo/b.md: deleted on origin/main too" in out.stdout
    assert "kept docs/tasks/todo/d.md: differs from origin/main" in out.stdout
    assert "uncommitted changes under docs" in out.stdout and "behind origin/main" in out.stdout
    assert (shared / "docs/tasks/todo/d.md").is_file()  # a real change is never dropped

    (shared / "docs/tasks/todo/d.md").unlink()
    assert run("stale", "--fix", cwd=shared).stdout.endswith("up to date with origin/main\n")
    assert git("status", "--porcelain", cwd=shared) == ""
    assert states(shared) == {"a": "todo", "c": "todo"}
    assert "Added on main." in (shared / "docs/tasks/todo/a.md").read_text()


def test_stale_fix_keeps_a_branch_where_it_is(shared, tmp_path):
    other = other_clone(tmp_path)
    run("new", "c", "--title", "C", cwd=other)
    commit_all(other, "plan c")
    git("push", "-q", cwd=other)
    git("switch", "-q", "-c", "feature", cwd=shared)
    out = run("stale", "--fix", cwd=shared, check=False)
    assert out.returncode == 1 and "on feature, not main: not fast-forwarding" in out.stdout


def test_stale_is_a_no_op_in_local_mode(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    assert run("stale", cwd=repo).stdout == "local mode: nothing to sync\n"


def test_dep_refuses_to_replan_claimed_work(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    run("start", "a", cwd=repo)
    assert "a is in-progress: its prerequisites are fixed" in fails("dep", "add", "a", "b", cwd=repo)
    run("dep", "add", "b", "a", cwd=repo)  # depending on claimed work is fine


def test_done_in_the_code_repo_is_a_working_tree_move(shared):
    assert "not in-progress" in fails("done", "a", cwd=shared)
    run("start", "a", "--no-pr", cwd=shared)
    git("fetch", "-q", "origin", cwd=shared)
    git("merge", "-q", "--ff-only", "origin/claim/a", cwd=shared)

    dest = run("done", "a", cwd=shared).stdout.strip()
    assert Path(dest).parent.parent.name == "done" and Path(dest).is_file()
    assert git("status", "--porcelain", cwd=shared) != ""
    assert run("ready", cwd=shared).stdout == "b\ttodo\tB\t0\t\t\t\n"


def test_release_moves_a_claimed_task_back(shared, tmp_path):
    assert "not in-progress" in fails("release", "a", "--no-pr", cwd=shared)
    run("start", "a", "--no-pr", cwd=shared)
    git("fetch", "-q", "origin", cwd=shared)
    git("merge", "-q", "--ff-only", "origin/claim/a", cwd=shared)
    git("push", "-q", cwd=shared)

    run("release", "a", "--tech-debt", "--no-pr", cwd=shared)
    git("fetch", "-q", "origin", cwd=shared)
    git("merge", "-q", "--ff-only", "origin/release/a", cwd=shared)
    assert states(shared)["a"] == "tech-debt"
    assert "claimed:" not in (shared / "docs/tasks/tech-debt/a.md").read_text()


def test_ship_pushes_the_data_changes_on_a_branch_from_main(shared, tmp_path):
    bare = tmp_path / "remote.git"
    assert "no uncommitted changes under docs" in fails("ship", "--title", "Nothing", "--no-pr", cwd=shared)
    run("new", "c", "--title", "C", "--after", "a", cwd=shared)
    (shared / "docs/tasks/todo/a.md").write_text((shared / "docs/tasks/todo/a.md").read_text() + "\nMore.\n")
    run("rm", "b", cwd=shared)
    (shared / "README").write_text("outside the data root\n")
    before = git("status", "--porcelain", cwd=shared)

    assert run("ship", "--title", "Plan: c after a!", "--no-pr", cwd=shared).stdout == "pushed ship/plan-c-after-a\n"
    assert "ship/plan-c-after-a" in remote_branches(bare)
    tree = set(git("ls-tree", "-r", "--name-only", "ship/plan-c-after-a", cwd=bare).splitlines())
    assert "docs/tasks/todo/c.md" in tree and "docs/tasks/todo/b.md" not in tree and "README" not in tree
    assert "More." in git("show", "ship/plan-c-after-a:docs/tasks/todo/a.md", cwd=bare)
    assert git("status", "--porcelain", cwd=shared) == before  # untouched until the PR merges
    assert "--merge needs the PR" in fails("ship", "--title", "x", "--merge", "--no-pr", cwd=shared)

    # Once main has it, `stale --fix` drops the local copies and nothing but the README stays dirty.
    git("fetch", "-q", "origin", cwd=shared)
    git("push", "-q", "origin", "origin/ship/plan-c-after-a:main", cwd=shared)
    run("stale", "--fix", cwd=shared)
    assert git("status", "--porcelain", cwd=shared) == "?? README"
    assert states(shared) == {"a": "todo", "c": "todo"}


def test_ship_refuses_changes_that_fail_validation(shared, tmp_path):
    (shared / "docs/tasks/todo/c.md").write_text("---\ntitle: C\nafter: [ghost]\narch: []\n---\n")
    err = fails("ship", "--title", "Broken", "--no-pr", cwd=shared)
    assert "sdd validate` fails" in err and "unknown prerequisite ghost" in err
    assert "ship/broken" not in remote_branches(tmp_path / "remote.git")


def test_start_branch_switches_to_the_task_branch_in_a_clean_checkout(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    (repo / "x").write_text("x")
    assert "uncommitted changes" in fails("start", "a", "--branch", cwd=repo)
    assert states(repo)["a"] == "todo"  # refused before claiming
    (repo / "x").unlink()
    assert run("start", "a", "--branch", cwd=repo).stdout == "claimed a\non branch a from main\n"
    assert git("branch", "--show-current", cwd=repo) == "a"


def test_start_branch_fails_instead_of_branching_from_a_stale_main(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    git("remote", "add", "origin", str(tmp_path / "missing.git"), cwd=repo)
    err = fails("start", "a", "--branch", cwd=repo)
    assert "could not fetch origin/main" in err and "stale main" in err
    assert git("branch", "--show-current", cwd=repo) == "main"
    assert states(repo)["a"] == "in-progress"  # the claim stands; only the branch is missing

    git("remote", "remove", "origin", cwd=repo)
    add_remote(repo, tmp_path / "remote.git")
    assert run("start", "b", "--branch", cwd=repo).stdout == "claimed b\non branch b from origin/main\n"


def test_start_branch_on_the_task_branch_of_an_earlier_attempt_keeps_its_commits(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    add_remote(repo, tmp_path / "remote.git")
    git("switch", "-q", "-c", "a", cwd=repo)
    (repo / "x").write_text("x")
    git("add", "x", cwd=repo)
    git("commit", "-q", "-m", "earlier attempt", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    assert run("start", "a", "--branch", cwd=repo).stdout == "claimed a\non branch a already, with its commits: merge origin/main into it\n"
    assert (git("branch", "--show-current", cwd=repo), git("rev-parse", "HEAD", cwd=repo)) == ("a", head)


def test_start_branch_in_shared_mode_needs_the_claim_on_main(shared):
    assert "--branch takes a single task" in fails("start", "a", "b", "--branch", cwd=shared)
    assert "needs the claim on main first" in fails("start", "a", "--branch", "--no-pr", cwd=shared)
    assert "--merge needs the claim PR" in fails("start", "a", "--merge", "--no-pr", cwd=shared)
    assert states(shared)["a"] == "todo"


def test_default_branch_is_asked_from_the_remote(tmp_path):
    repo = init_repo(tmp_path / "repo", branch="trunk")
    run("init", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    commit_all(repo)
    add_remote(repo, tmp_path / "remote.git", branch="trunk")
    assert "refs/remotes/origin/HEAD" not in git("for-each-ref", cwd=repo)

    run("start", "a", "--no-pr", cwd=repo)
    bare = tmp_path / "remote.git"
    assert git("merge-base", "--is-ancestor", "trunk", "claim/a", cwd=bare) == ""


def test_done_in_a_separate_data_repo_opens_a_branch_there(tmp_path):
    code = init_repo(tmp_path / "code")
    data = init_repo(tmp_path / "data")
    run("init", "../data", cwd=code)
    run("new", "a", "--title", "A", cwd=code)
    commit_all(data, "plan")
    add_remote(data, tmp_path / "data.git")
    assert run("root", cwd=code).stdout == f"{data}\nmode: shared\n"

    run("start", "a", "--no-pr", cwd=code)
    assert "claim/a" in remote_branches(tmp_path / "data.git")
    git("fetch", "-q", "origin", cwd=data)
    git("merge", "-q", "--ff-only", "origin/claim/a", cwd=data)
    git("push", "-q", cwd=data)

    assert run("done", "a", "--no-pr", cwd=code).stdout == "pushed done/a\n"
    assert "done/a" in remote_branches(tmp_path / "data.git")
    assert states(code)["a"] == "in-progress"  # the move lives on the branch, not in the checkout
    assert git("status", "--porcelain", cwd=data) == ""


def test_a_bug_is_a_state_of_its_own_started_and_parked_like_tech_debt(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "b", "--title", "Broken", "--bug", cwd=repo)
    assert "not allowed with" in fails("new", "c", "--title", "C", "--bug", "--tech-debt", cwd=repo)
    assert states(repo) == {"b": "bug"}
    assert run("ready", cwd=repo).stdout == "b\tbug\tBroken\t0\t\t\t\n"
    run("start", "b", cwd=repo)
    run("release", "b", "--bug", cwd=repo)
    assert states(repo) == {"b": "bug"}


def test_local_mode_claims_and_finishes_with_plain_moves(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    run("new", "a", "--title", "A", cwd=repo)
    assert run("start", "a", cwd=repo).stdout == "claimed a\n"
    assert states(repo)["a"] == "in-progress"
    run("release", "a", cwd=repo)
    assert states(repo)["a"] == "todo"
    run("start", "a", cwd=repo)
    run("done", "a", cwd=repo)
    assert states(repo)["a"].startswith("done/")
    assert git("status", "--porcelain", cwd=repo) == ""


def test_moves_keep_relative_links_and_validate_flags_broken_ones(repo, tmp_path):
    data = tmp_path / "data"
    run("init", "--local", data, cwd=repo)
    store = adr(repo, "store", "--title", "Store", "--areas", "backend")
    run("new", "a", "--title", "A", cwd=repo)
    task = data / "tasks/todo/a.md"
    task.write_text(task.read_text() + f"See [the store](../../arch/{store}.md#decision), [q](../../questions/open/q.md) and [docs](https://example.com).\n"
                    "Call `Invoke[Req](ctx, cred)` or\n\n```go\nm[k](x)\n```\n")
    question = Path(run("ask", "q", "--title", "Q", "--task", "a", cwd=repo).stdout.strip())
    fill_question(question)
    run("start", "a", cwd=repo)
    run("done", "a", cwd=repo)
    done = next((data / "tasks/done").glob("*/a.md"))
    assert f"[the store](../../../arch/{store}.md#decision), [q](../../../questions/open/q.md) and [docs](https://example.com)" in done.read_text()
    assert "`Invoke[Req](ctx, cred)`" in done.read_text() and "\nm[k](x)\n" in done.read_text()
    assert "links that don't resolve" not in run("validate", cwd=repo).stdout

    fill_question(question, answer="Yes.")
    run("answer", "q", cwd=repo)  # a link to a question by its folder goes stale once it is answered
    assert f"warning: {done}: links that don't resolve: ../../../questions/open/q.md\n" in run("validate", cwd=repo).stdout


# --- the hosting service -------------------------------------------------------------------

def test_init_records_the_repos_host_and_merge_and_keeps_them_when_run_again(repo):
    run("init", "--host", "github", "--merge-method", "rebase", "--auto-merge", "yes", cwd=repo)
    run("init", cwd=repo)
    assert "sdd: docs\nsdd-host: github\nsdd-merge: rebase auto\n\n" in (repo / "AGENTS.md").read_text()
    assert "older version" not in run("validate", cwd=repo).stdout
    run("init", "--auto-merge", "no", cwd=repo)
    assert "sdd: docs\nsdd-host: github\nsdd-merge: rebase\n\n" in (repo / "AGENTS.md").read_text()
    assert "invalid choice: 'gitlab'" in fails("init", "--host", "gitlab", cwd=repo)
    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text().replace("sdd-host: github", "sdd-host: gitlab"))  # by hand
    assert "`sdd-host: gitlab`: the workflow supports github" in fails("host", "pr-state", "1", cwd=repo)


def test_init_records_the_models_of_orchestrated_runs_per_slot_and_config_reads_them(repo):
    run("init", "--model-stronger", "fable", "--model-default", "claude-opus-5-5", cwd=repo)
    run("init", "--model-light", "haiku", cwd=repo)
    assert "sdd: docs\nsdd-models: default=claude-opus-5-5 light=haiku stronger=fable\n\n" in (repo / "AGENTS.md").read_text()
    assert "older version" not in run("validate", cwd=repo).stdout
    run("init", "--model-stronger", "none", cwd=repo)
    assert json.loads(run("config", "--json", cwd=repo).stdout) == {
        "host": "github", "merge_method": "squash", "auto_merge": False, "models": {"default": "claude-opus-5-5", "light": "haiku"}, "review_areas": [],
        "push_dropped": None}
    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text().replace("light=haiku", "cheap=haiku"))  # by hand
    assert "give any of default=<model> light=<model> stronger=<model>" in fails("config", cwd=repo)


def test_init_records_the_areas_the_user_reviews_and_config_reads_them(repo, tmp_path):
    run("init", "--review-area", "web/ui", "ios", cwd=repo)
    run("init", "--model-light", "haiku", cwd=repo)  # kept when not given
    assert "sdd: docs\nsdd-models: light=haiku\nsdd-review-areas: web/ui ios\n\n" in (repo / "AGENTS.md").read_text()
    assert "older version" not in run("validate", cwd=repo).stdout
    assert json.loads(run("config", "--json", cwd=repo).stdout)["review_areas"] == ["web/ui", "ios"]
    assert "review areas: web/ui ios" in run("config", cwd=repo).stdout
    run("init", "--review-area", "backend", cwd=repo)
    assert json.loads(run("config", "--json", cwd=repo).stdout)["review_areas"] == ["backend"]
    assert "`none` alone" in fails("init", "--review-area", "none", "ios", cwd=repo)
    assert "invalid area 'web ui'" in fails("init", "--review-area", "web ui", cwd=repo)
    for slashed in ("web/ui/", "/web", "web//ui"):
        assert f"invalid review area '{slashed}'" in fails("init", "--review-area", slashed, cwd=repo)
    assert json.loads(run("config", "--json", cwd=repo).stdout)["review_areas"] == ["backend"]
    run("init", "--review-area", "none", cwd=repo)
    assert "sdd-review-areas" not in (repo / "AGENTS.md").read_text()
    assert "review areas" not in run("config", cwd=repo).stdout
    assert "only apply to shared mode" in fails("init", "--local", str(tmp_path / "data"), "--review-area", "ios", cwd=repo)


def test_init_records_what_runs_push_of_a_dropped_tasks_work_and_config_reads_it(repo):
    run("init", "--push-dropped", "all", cwd=repo)
    run("init", "--review-area", "ios", cwd=repo)  # kept when not given
    assert "sdd: docs\nsdd-review-areas: ios\nsdd-push-dropped: all\n\n" in (repo / "AGENTS.md").read_text()
    assert json.loads(run("config", "--json", cwd=repo).stdout)["push_dropped"] == "all"
    assert "push dropped: all" in run("config", cwd=repo).stdout
    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text().replace("sdd-push-dropped: all", "sdd-push-dropped: wip"))  # by hand
    assert "`sdd-push-dropped: wip`: give one of committed, all, none" in fails("config", cwd=repo)


def test_claims_wait_until_the_host_says_merged_and_delete_their_branch(shared, tmp_path, gh):
    gh.online()
    url = "https://github.com/o/r/pull/9"
    assert run("start", "a", "--merge", cwd=shared).stdout == f"{url}\nmerged {url}\n"
    assert [c[:2] for c in gh.calls()] == [["pr", "create"], ["pr", "merge"], ["pr", "view"]]
    assert "claim/a" not in remote_branches(tmp_path / "remote.git")  # deleted once merged: the next claim of a reuses the name

    run("new", "c", "--title", "C", cwd=shared)
    commit_all(shared, "plan c")
    git("push", "-q", "origin", "HEAD:main", cwd=shared)
    gh.view(9, {"state": "OPEN", "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"})
    assert f"{url} didn't merge: conflict" in fails("start", "c", "--merge", cwd=shared)


@pytest.mark.parametrize("view, state", [
    ({"state": "MERGED"}, "merged"),
    ({"state": "CLOSED"}, "closed"),
    ({"state": "OPEN", "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}, "conflict"),
    ({"state": "OPEN", "mergeStateStatus": "BLOCKED", "statusCheckRollup": [{"name": "unit", "conclusion": "FAILURE"}, {"context": "lint", "state": "SUCCESS"}]},
     "failed unit"),
    # A check that isn't required fails without blocking the merge.
    ({"state": "OPEN", "mergeStateStatus": "UNSTABLE", "statusCheckRollup": [{"name": "flaky", "conclusion": "FAILURE"}]}, "open"),
    ({"state": "OPEN", "mergeStateStatus": "BEHIND"}, "behind"),
    ({"state": "OPEN", "mergeStateStatus": "BLOCKED", "autoMergeRequest": {"mergeMethod": "SQUASH"}}, "waiting"),
])
def test_the_github_host_reads_a_prs_state_from_what_gh_says(repo, gh, view, state):
    gh.pr("a", 12)
    data = gh.load()
    data["views"]["12"] = view
    gh.save(data)
    assert run("host", "pr-state", "12", cwd=repo).stdout == f"{state}\n"


def test_the_github_host_merges_the_way_the_section_records(repo, gh):
    gh.pr("a", 12)
    run("host", "pr-merge", "12", "abc", cwd=repo)
    run("init", "--merge-method", "rebase", "--auto-merge", "yes", cwd=repo)
    run("host", "pr-merge", "12", cwd=repo)
    assert [c for c in gh.calls() if c[:2] == ["pr", "merge"]] == [["pr", "merge", "12", "--squash", "--match-head-commit", "abc"],
                                                                   ["pr", "merge", "12", "--rebase", "--auto"]]


def test_the_github_host_tries_a_refused_merge_again_only_while_the_pr_reads_as_open(repo, gh):
    gh.pr("a", 12)
    gh.view(12, {"state": "OPEN", "mergeStateStatus": "UNKNOWN"})  # GitHub hasn't computed mergeability yet
    data = gh.load()
    data["refuse"] = 1
    gh.save(data)
    run("host", "pr-merge", "12", cwd=repo)
    assert [c[:2] for c in gh.calls()] == [["pr", "merge"], ["pr", "view"], ["pr", "merge"]]

    gh.clear_calls()
    gh.view(12, {"state": "OPEN", "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"})
    data = gh.load()
    data["refuse"] = 1
    gh.save(data)
    assert "not mergeable" in fails("host", "pr-merge", "12", cwd=repo)
    assert [c[:2] for c in gh.calls()] == [["pr", "merge"], ["pr", "view"]]


def test_a_host_call_the_network_cut_off_is_tried_again_and_exits_75_once_retries_run_out(repo, gh):
    gh.pr("a", 9)
    gh.down("pr view", 2)
    assert run("host", "pr-state", "9", cwd=repo).stdout == "merged\n"  # through both retries
    assert [c[:3] for c in gh.calls()] == [["pr", "view", "9"]] * 3
    gh.down("pr view", -1)
    r = run("host", "pr-state", "9", cwd=repo, check=False)
    assert r.returncode == 75 and "out of reach after retrying" in r.stderr
    gh.down("pr view", 0)
    gh.clear_calls()
    r = run("host", "pr-body", "10", cwd=repo, check=False)  # a request GitHub turned down isn't tried again
    assert r.returncode == 1 and len(gh.calls()) == 1


@pytest.mark.parametrize("times, code", [(2, 0), (3, 1)])
def test_a_fetch_that_cant_lock_its_ref_is_tried_again_and_fails_as_itself_once_retries_run_out(shared, tmp_path, times, code):
    left, script = tmp_path / "fetches-to-fail", tmp_path / "ghbin" / "git"
    left.write_text("x\n" * times)
    script.write_text(f"""#!/bin/sh
if [ "$1" = fetch ] && [ -s "{left}" ]; then
  sed -i 1d "{left}"
  echo "error: cannot lock ref 'refs/remotes/origin/main': is at 0a1be5e but expected 7ed339c" >&2
  exit 1
fi
exec "{shutil.which('git')}" "$@"
""")
    script.chmod(0o755)
    run("new", "c", "--title", "C", cwd=shared)
    r = run("ship", "--title", "Plan", "--no-pr", cwd=shared, check=False)
    assert r.returncode == code and left.read_text() == ""
    assert ("cannot lock ref" in r.stderr) == bool(code)


def test_start_run_again_picks_up_the_claim_it_pushed_and_another_checkout_doesnt(shared, tmp_path, gh):
    gh.online()
    gh.down("pr merge", -1)
    assert run("start", "a", "--merge", cwd=shared, check=False).returncode == 75
    other = tmp_path / "other"
    git("worktree", "add", "-q", "--detach", str(other), "HEAD", cwd=shared)
    assert "could not push claim/a" in fails("start", "a", "--merge", cwd=other)

    gh.down("pr merge", 0)
    gh.clear_calls()
    assert run("start", "a", "--merge", cwd=shared).stdout == "9 (the claim this checkout pushed earlier)\nmerged 9\n"
    assert [c[:2] for c in gh.calls()] == [["pr", "list"], ["pr", "merge"], ["pr", "view"]]
    assert "claim/a" not in remote_branches(tmp_path / "remote.git")


def test_start_run_again_leaves_a_claim_branch_someone_else_pushed_since_to_them(shared, tmp_path, gh):
    gh.online()
    gh.down("pr merge", -1)
    assert run("start", "a", "--merge", cwd=shared, check=False).returncode == 75
    git("push", "-q", "origin", "--delete", "claim/a", cwd=shared)  # its PR closed and the branch deleted
    other = tmp_path / "other"
    git("worktree", "add", "-q", "--detach", str(other), "HEAD", cwd=shared)
    run("start", "a", "--no-pr", cwd=other)

    gh.down("pr merge", 0)
    assert "could not push claim/a" in fails("start", "a", "--merge", cwd=shared)


def test_start_run_again_after_its_claim_landed_goes_on_without_claiming_again(shared, tmp_path, gh):
    gh.online()
    gh.down("pr view", -1)  # the merge went through, then the network went
    assert run("start", "a", "--merge", cwd=shared, check=False).returncode == 75
    git("fetch", "-q", "origin", "claim/a", cwd=shared)
    git("push", "-q", "origin", "FETCH_HEAD:refs/heads/main", cwd=shared)

    gh.down("pr view", 0)
    gh.clear_calls()
    assert run("start", "a", "--merge", cwd=shared).stdout == "a: the claim this checkout pushed earlier is on main\n"
    assert gh.calls() == []
    assert "claim/a" not in remote_branches(tmp_path / "remote.git")


# --- blockers ------------------------------------------------------------------------------


def test_blockers_are_the_questions_that_alone_hold_up_a_task(repo):
    for slug, after in (("a", []), ("b", ["a"]), ("c", ["b"]), ("d", []), ("e", ["d"])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=repo)
    # Blocks `a`, which is otherwise ready, with b and c waiting behind it.
    fill_question(Path(run("ask", "key", "--title", "Per key?", "--blocks", "a", "--task", "a", cwd=repo).stdout.strip()))
    # Blocks `d`, otherwise ready, with only e behind it.
    fill_question(Path(run("ask", "ttl", "--title", "How long?", "--blocks", "d", "--task", "d", cwd=repo).stdout.strip()))
    # Blocks `c`, which waits on `b` anyway, so it isn't holding anything up yet.
    fill_question(Path(run("ask", "later", "--title", "Later?", "--blocks", "c", "--task", "c", cwd=repo).stdout.strip()))
    # Open but blocks nothing: counted, not listed.
    fill_question(Path(run("ask", "note", "--title", "Note?", "--task", "a", cwd=repo).stdout.strip()))

    out = run("blockers", cwd=repo).stdout.splitlines()
    assert out[0] == "open: 4"
    assert [line.split("\t")[:4] for line in out[1:]] == [["key", "Per key?", "a", "3"], ["ttl", "How long?", "d", "2"]]

    import json
    data = json.loads(run("blockers", "--json", cwd=repo).stdout)
    assert data["open"] == 4
    assert [(r["slug"], r["blocks"], r["downstream"]) for r in data["blockers"]] == [("key", ["a"], 3), ("ttl", ["d"], 2)]

    run("defer", "ttl", "--until", "a", cwd=repo)
    assert run("blockers", cwd=repo).stdout.startswith("open: 3\nkey\t")


def test_blockers_include_claimed_tasks_held_for_an_answer(repo, tmp_path):
    run("init", "--local", tmp_path / "data", cwd=repo)
    for slug, after in (("a", []), ("b", ["a"]), ("c", [])):
        run("new", slug, "--title", slug.upper(), *(["--after", *after] if after else []), cwd=repo)
    run("start", "a", cwd=repo)
    # The worker built `a` and found a decision only the user can make: the PR waits, and so does b.
    fill_question(Path(run("ask", "shape", "--title", "Shape?", "--blocks", "a", "--task", "a", cwd=repo).stdout.strip()))
    fill_question(Path(run("ask", "later", "--title", "Later?", "--blocks", "b", "--task", "b", cwd=repo).stdout.strip()))  # b waits on a anyway
    out = run("blockers", cwd=repo).stdout.splitlines()
    assert out == ["open: 2", "shape\tShape?\ta (in-progress)\t2\t" + out[1].split("\t")[-1]]
    import json
    row = json.loads(run("blockers", "--json", cwd=repo).stdout)["blockers"][0]
    assert (row["blocks"], row["held"], row["downstream"]) == (["a"], ["a"], 2)
    fill_question(tmp_path / "data/questions/open/shape.md", answer="Round.")
    run("answer", "shape", cwd=repo)
    assert run("blockers", cwd=repo).stdout == "no question alone blocks a task (1 open)\n"


def test_blockers_main_reads_the_remote_branch_not_the_checkout(shared):
    # On the remote: `a` is ready and nothing blocks it. Locally, an unpushed question blocks it.
    fill_question(Path(run("ask", "q", "--title", "Q?", "--blocks", "a", "--task", "a", cwd=shared).stdout.strip()))
    assert run("blockers", cwd=shared).stdout == "open: 1\nq\tQ?\ta\t2\t" + run("blockers", cwd=shared).stdout.split("\t")[-1]
    assert run("blockers", "--main", cwd=shared).stdout == "no question alone blocks a task (0 open)\n"
    commit_all(shared, "ask")
    git("push", "-q", "origin", "main", cwd=shared)
    assert run("blockers", "--main", cwd=shared).stdout.startswith("open: 1\nq\tQ?\ta\t2\t")


def test_blockers_main_reads_git_objects_without_a_worktree(shared):
    import json
    run("new", "c", "--title", "Café ☕", cwd=shared)  # sizes in the object stream are bytes
    run("new", "d", "--title", "D", "--after", "c", cwd=shared)
    (shared / "docs/tasks/done/2026-11-18").mkdir(parents=True)
    git("mv", "docs/tasks/todo/a.md", "docs/tasks/done/2026-11-18/a.md", cwd=shared)
    fill_question(Path(run("ask", "q", "--title", "Ünïcode?", "--blocks", "b", "--task", "b", cwd=shared).stdout.strip()))
    fill_question(Path(run("ask", "r", "--title", "R?", "--blocks", "c", "--task", "c", cwd=shared).stdout.strip()))
    fill_question(Path(run("ask", "s", "--title", "S?", "--blocks", "d", "--task", "d", cwd=shared).stdout.strip()), answer="Yes.")
    run("answer", "s", cwd=shared)
    commit_all(shared, "plan")
    git("push", "-q", "origin", "main", cwd=shared)
    # A worktree can't be added now, so `--main` commands that check one out fail, and blockers doesn't need one.
    (shared / ".git/worktrees").write_text("")
    assert "worktree" in fails("--main", "ready", cwd=shared)
    on_main = json.loads(run("blockers", "--main", "--json", cwd=shared).stdout)
    assert on_main == json.loads(run("blockers", "--json", cwd=shared).stdout)
    assert [(r["slug"], r["title"], r["blocks"]) for r in on_main["blockers"]] == [("r", "R?", ["c"]), ("q", "Ünïcode?", ["b"])]


def test_blockers_main_reads_only_tasks_and_questions(shared):
    (shared / "docs/specs").mkdir(exist_ok=True)
    (shared / "docs/specs/latin1.md").write_bytes("Caf\xe9\n".encode("latin-1"))
    commit_all(shared, "spec")
    git("push", "-q", "origin", "main", cwd=shared)
    assert run("blockers", "--main", cwd=shared).stdout == "no question alone blocks a task (0 open)\n"


def test_main_flag_reads_the_remote_branch_for_read_only_commands(shared, repo, tmp_path):
    run("new", "c", "--title", "C", cwd=shared)
    assert "c\ttodo" in run("ready", cwd=shared).stdout
    assert "c\ttodo" not in run("--main", "ready", cwd=shared).stdout
    assert "unknown task: c" in fails("--main", "show", "c", cwd=shared)
    assert "read-only commands" in fails("--main", "new", "d", "--title", "D", cwd=shared)
    assert not (shared / "docs/tasks/todo/d.md").exists()

    run("init", "--local", tmp_path / "data", cwd=repo)
    assert "local mode" in fails("--main", "ready", cwd=repo)


def test_changes_tells_docs_from_code_and_tasks_that_left_the_open_states(repo):
    run("new", "a", "--title", "A", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    (repo / "README.md").write_text("# Repo\n")
    (repo / "prompts").mkdir()
    (repo / "prompts/system.md").write_text("You are a scheduler.\n")
    commit_all(repo, "base")
    base = git("rev-parse", "HEAD", cwd=repo)

    def changes(*docs):
        return run("changes", f"{base}..HEAD", *(["--docs", *docs] if docs else []), cwd=repo).stdout.splitlines()

    git("mv", "docs/tasks/todo/a.md", "docs/tasks/in-progress/a.md", cwd=repo)  # a claim: still open
    (repo / "README.md").write_text("# The repo\n")
    commit_all(repo)
    assert changes() == ["code", "  README.md"]  # Markdown is code unless named
    assert changes("README.md") == ["docs"]

    (repo / "prompts/system.md").write_text("You are a booking assistant.\n")
    commit_all(repo)
    assert changes("README.md") == ["code", "  prompts/system.md"]
    git("checkout", base, "--", "prompts", cwd=repo)
    commit_all(repo)
    git("mv", "prompts/system.md", "docs/system.md", cwd=repo)
    commit_all(repo)
    assert changes("README.md") == ["code", "  prompts/system.md"]  # moved into the data root, gone from where code read it
    git("mv", "docs/system.md", "prompts/system.md", cwd=repo)
    commit_all(repo)

    (repo / "docs/tasks/done/2026-11-18").mkdir(parents=True)
    git("mv", "docs/tasks/in-progress/a.md", "docs/tasks/done/2026-11-18/a.md", cwd=repo)
    git("mv", "docs/tasks/todo/b.md", "docs/tasks/todo/b2.md", cwd=repo)
    commit_all(repo)
    assert changes("README.md") == ["tasks", "  a", "  b"]

    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text().replace("sdd: docs", "sdd: ./docs"))
    commit_all(repo)
    assert changes("README.md", "AGENTS.md") == ["code", "  the `sdd:` line in AGENTS.md or CLAUDE.md"]
    assert run("changes", "HEAD", cwd=repo).stdout == "docs\n"


# --- light tasks and escalations -----------------------------------------------------------


def test_new_light_marks_the_task_and_ready_and_show_say_so(repo):
    run("new", "a", "--title", "A", "--light", "--needs", "user", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    run("new", "t", "--title", "T", "--after", "a", "b", cwd=repo)
    assert "worker: light\n" in (repo / "docs/tasks/todo/a.md").read_text()
    assert "worker" not in (repo / "docs/tasks/todo/b.md").read_text()
    assert run("ready", cwd=repo).stdout == "a\ttodo\tA\t1\tuser\tlight\t\nb\ttodo\tB\t1\t\t\t\n"
    assert run("ready", "--for", "t", cwd=repo).stdout == "a\ttodo\tA\t1\tuser\tlight\t\t2\nb\ttodo\tB\t1\t\t\t\t2\n"
    assert "worker: light\n" in run("show", "a", cwd=repo).stdout
    assert "worker:" not in run("show", "b", cwd=repo).stdout
    assert "worker: light\n" in run("brief", "a", cwd=repo).stdout


def test_validate_rejects_a_worker_that_is_not_light_and_escalating_a_task_that_is_not(repo):
    run("new", "a", "--title", "A", "--light", cwd=repo)
    run("new", "b", "--title", "B", cwd=repo)
    a, b = repo / "docs/tasks/todo/a.md", repo / "docs/tasks/todo/b.md"
    a.write_text(a.read_text().replace("worker: light", "worker: light\nescalated: 2"))
    assert run("validate", cwd=repo).returncode == 0

    b.write_text(b.read_text().replace("title: B", "title: B\nworker: heavy"))
    out = run("validate", cwd=repo, check=False)
    assert out.returncode == 1 and f"{b}: worker must be `light`, got 'heavy'" in out.stdout

    b.write_text(b.read_text().replace("worker: heavy", "escalated: 1"))
    out = run("validate", cwd=repo, check=False)
    assert out.returncode == 1 and f"{b}: escalated needs worker: light" in out.stdout

    b.write_text(b.read_text().replace("escalated: 1", "worker: light\nescalated: soon"))
    out = run("validate", cwd=repo, check=False)
    assert out.returncode == 1 and f"{b}: escalated must be the review round" in out.stdout


def claimed_light_tasks(repo, tmp_path, *slugs, plain=()):
    """Local-mode tasks, light and `plain` ones, all in progress."""
    data = tmp_path / "data"
    run("init", "--local", data, cwd=repo)
    for slug in slugs:
        run("new", slug, "--title", slug.upper(), "--light", cwd=repo)
    for slug in plain:
        run("new", slug, "--title", slug.upper(), cwd=repo)
    run("start", *slugs, *plain, cwd=repo)
    return data


def test_escalate_marks_a_light_task_once(repo, tmp_path):
    data = claimed_light_tasks(repo, tmp_path, "a", plain=["p"])
    run("new", "t", "--title", "T", "--light", cwd=repo)
    task = data / "tasks/in-progress/a.md"
    assert run("escalate", "a", "--round", 2, cwd=repo).stdout == "escalated a: round 2\n"
    assert "escalated: 2\n" in task.read_text()
    assert "escalated: 2\n" in run("show", "a", cwd=repo).stdout
    assert run("validate", cwd=repo).returncode == 0

    before = task.read_text()
    assert "already escalated (round 2)" in run("escalate", "a", "--round", 2, cwd=repo).stdout
    assert "already escalated (round 2)" in run("escalate", "a", "--round", 3, cwd=repo).stdout  # the first round stays
    assert task.read_text() == before

    assert "isn't a light task" in fails("escalate", "p", "--round", 1, cwd=repo)
    assert "t is todo" in fails("escalate", "t", "--round", 1, cwd=repo)
    assert "from 1" in fails("escalate", "a", "--round", 0, cwd=repo)
    assert "unknown task" in fails("escalate", "zzz", "--round", 1, cwd=repo)
    fails("escalate", "a", cwd=repo)  # --round is required

    run("done", "a", cwd=repo)
    run("done", "p", cwd=repo)
    run("start", "t", cwd=repo)
    assert "escalated t: round 4" in run("escalate", "t", "--round", 4, cwd=repo).stdout
    run("done", "t", cwd=repo)
    assert "escalated: 4\n" in next((data / "tasks/done").glob("*/t.md")).read_text()


def test_escalations_count_the_done_light_tasks_that_were_escalated(repo, tmp_path, gh):
    data = claimed_light_tasks(repo, tmp_path, "a", "b", "c", plain=["p"])
    run("escalate", "a", "--round", 2, cwd=repo)
    run("escalate", "c", "--round", 1, cwd=repo)
    run("new", "open", "--title", "Open", "--light", cwd=repo)
    assert run("escalations", cwd=repo).stdout == "light: 0 done, 0 escalated (0%)\n"

    for slug in ("a", "b", "c", "p"):
        run("done", slug, cwd=repo)
    assert run("escalations", cwd=repo).stdout == "light: 3 done, 2 escalated (67%)\na\t2\tA\nc\t1\tC\n"
    assert gh.calls() == []

    run("start", "open", cwd=repo)
    run("done", "open", cwd=repo)
    assert run("escalations", cwd=repo).stdout.startswith("light: 4 done, 2 escalated (50%)\n")
    assert (data / "tasks/done").is_dir()


# --- what to do next on a PR ---------------------------------------------------------------


def parsed(out):
    return dict(line.split(": ", 1) for line in out.splitlines())


# (the PR's markers in order, what `sdd round` says besides pr, reviews, decisions and rules): one row per row of the
# decision table. A review is (round, findings), its commit r<position>; a decisions marker is (round,), commit d<position>. A final
# fix's decisions that land unreviewed need real commits to measure: `test_round_lets_only_a_small_final_fix_land_without_a_re_review`.
ROUNDS = [
    ([], {"round": "1", "next": "review", "agent": "fresh", "model": "default"}),
    ([("r", 1, "0/0/0/0")], {"round": "1", "next": "approve", "commit": "r0"}),
    ([("r", 1, "0/0/0/2")], {"round": "1", "next": "final-fix", "agent": "resume"}),
    ([("r", 5, "0/0/0/2")], {"round": "5", "next": "final-fix", "agent": "resume"}),
    ([("r", 6, "0/0/0/2")], {"round": "6", "next": "final-fix", "agent": "resume"}),
    # a final fix that can't land unreviewed (its decisions don't count what it left unfixed) gets a re-review up to the cap, not past it
    ([("r", 5, "0/0/0/1"), ("d", 5)], {"round": "6", "next": "review", "agent": "fresh", "model": "stronger", "range": "r0..d1"}),
    ([("r", 6, "0/0/0/1"), ("d", 6)], {"round": "6", "next": "stop"}),
    ([("r", 1, "0/0/1/3")], {"round": "1", "next": "fix", "agent": "fresh", "model": "default"}),
    ([("r", 1, "1/0/0/0")], {"round": "1", "next": "fix", "agent": "fresh", "model": "default"}),
    ([("r", 3, "0/1/0/0")], {"round": "3", "next": "fix", "agent": "fresh", "model": "default"}),
    ([("r", 4, "0/1/0/0")], {"round": "4", "next": "fix", "agent": "fresh", "model": "stronger"}),
    ([("r", 5, "0/0/1/0")], {"round": "5", "next": "fix", "agent": "fresh", "model": "stronger"}),
    ([("r", 6, "0/0/1/0")], {"round": "6", "next": "stop"}),
    # a final fix whose decisions don't count its rejections (posted before they did) can't show it rejected none
    ([("r", 1, "0/0/0/1"), ("d", 1)], {"round": "2", "next": "review", "agent": "fresh", "model": "default", "range": "r0..d1"}),
    ([("r", 1, "0/0/1/1"), ("d", 1)], {"round": "2", "next": "review", "agent": "fresh", "model": "default", "range": "r0..d1"}),
    ([("r", 1, "0/0/1/0"), ("d", 1), ("r", 2, "0/0/1/0"), ("d", 2), ("r", 3, "0/1/0/0"), ("d", 3)],
     {"round": "4", "next": "review", "agent": "fresh", "model": "stronger", "range": "r4..d5"}),
]


def markers_of(gh, number, spec):
    ids = {"r": [], "d": []}
    for i, (kind, rnd, *rest) in enumerate(spec):
        if kind == "r":
            ids["r"].append(gh.review(number, rnd, f"r{i}", rest[0]))
        else:
            ids["d"].append(gh.decisions(number, rnd, ids["r"][-1], f"d{i}"))
    return ids


@pytest.mark.parametrize("spec,expected", ROUNDS, ids=[f"row{i}" for i in range(len(ROUNDS))])
def test_round_says_what_the_orchestrator_does_next(repo, gh, spec, expected):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    ids = markers_of(gh, number, spec)
    out = parsed(run("round", "a", cwd=repo).stdout)
    assert out.pop("pr") == "12"
    assert out.pop("rules") == "dispatch.md"
    assert out.pop("reviews", "") == " ".join(map(str, ids["r"]))
    assert out.pop("decisions", "") == " ".join(map(str, ids["d"]))
    assert out == expected


def write_files(repo, files):
    """Each path's text appended, or its bytes written."""
    for name, content in files.items():
        path = repo / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text((path.read_text() if path.exists() else "") + content)


def lows_and_final_fix(gh, repo, fixes, unfixed=0, between=None):
    """A review with only lows of the repo's HEAD, then (after `between()`) the decisions of a final fix that commits `fixes`."""
    number = gh.pr("a")
    reviewed = git("rev-parse", "HEAD", cwd=repo)
    # outside= is from reviews posted before the final fix took every low: they still read
    review = gh.comment(number, f"<!-- sdd-review pr={number} round=1 commit={reviewed} findings=0/0/0/2 outside=2 -->\n\nTwo lows.")
    if between:
        between()
    if fixes:
        write_files(repo, fixes)
        commit_all(repo, "final fix")
    fixed = git("rev-parse", "HEAD", cwd=repo)
    gh.decisions(number, 1, review, fixed, unfixed=unfixed)
    return f"{reviewed}..{fixed}"


def built(repo):
    run("new", "a", "--title", "A", cwd=repo)
    write_files(repo, {".gitattributes": "*.gen linguist-generated\n", "a.txt": "a\n", "b.txt": "b\n", "catalog.gen": "old\n", "logo.bin": b"\0old"})
    commit_all(repo, "build")


def assert_lands(repo, fix_range, lands):
    out = parsed(run("round", "a", cwd=repo).stdout)
    if lands:
        assert (out["round"], out["next"], out["unreviewed"]) == ("1", "approve", fix_range)
    else:
        assert (out["round"], out["next"], out["range"]) == ("2", "review", fix_range) and "unreviewed" not in out


@pytest.mark.parametrize("fixes, unfixed, lands", [
    ({"a.txt": "x\n" * 20}, 0, True),
    ({"a.txt": "x\n" * 21}, 0, False),
    ({"a.txt": "x\n"}, 1, False),
    ({"a.txt": "x\n", "new.txt": "new\n"}, 0, False),
    ({"a.txt": "x\n", "logo.bin": b"\0new"}, 0, False),
    ({"a.txt": "x\n" * 20, "catalog.gen": "y\n" * 50, "split.gen": "z\n"}, 0, True),
    ({".gitattributes": "*.txt linguist-generated\n", "a.txt": "x\n" * 30}, 0, False),
    ({}, 0, False),
], ids=["20-lines", "21-lines", "a-low-unfixed", "a-new-file", "a-binary", "generated-files-left-out", "the-fix-marks-itself-generated",
        "nothing-changed"])
def test_round_lets_only_a_small_final_fix_land_without_a_re_review(repo, gh, fixes, unfixed, lands):
    built(repo)
    assert_lands(repo, lows_and_final_fix(gh, repo, fixes, unfixed), lands)


@pytest.mark.parametrize("merge, lands", [("main", True), ("main-resolved-by-hand", False), ("main-taking-one-side", False), ("a-side-branch", False)])
def test_round_leaves_out_only_what_a_clean_merge_of_main_brought_into_a_final_fix(repo, gh, tmp_path, merge, lands):
    built(repo)
    add_remote(repo, tmp_path / "remote.git")
    git("checkout", "-q", "-b", "a", cwd=repo)
    (repo / "a.txt").write_text("branch\n")
    commit_all(repo, "the PR")
    merged = "side" if merge == "a-side-branch" else "main"

    def merge_in():
        git("checkout", "-q", "-b" if merged == "side" else "-q", merged, cwd=repo)
        write_files(repo, {"merged.txt": "new\n", "b.txt": "merged\n" * 50})
        if merge != "main" and merged == "main":
            (repo / "a.txt").write_text("main\n")
        commit_all(repo, f"on {merged}")
        if merged == "main":
            git("push", "-q", "origin", "main", cwd=repo)
        git("checkout", "-q", "a", cwd=repo)
        if subprocess.run(["git", "merge", "-q", "--no-ff", "--no-edit", merged], cwd=repo, capture_output=True).returncode:
            if merge == "main-taking-one-side":
                git("checkout", "--theirs", "a.txt", cwd=repo)
            else:
                (repo / "a.txt").write_text("both\n")
            commit_all(repo, f"merge {merged}")

    assert_lands(repo, lows_and_final_fix(gh, repo, {"b.txt": "x\n"}, between=merge_in), lands)


def test_round_sends_a_final_fix_whose_commit_it_cannot_get_to_a_re_review(repo, gh):
    built(repo)
    number = gh.pr("a")
    reviewed = git("rev-parse", "HEAD", cwd=repo)
    review = gh.review(number, 1, reviewed, "0/0/0/1")
    gh.decisions(number, 1, review, "0" * 40, unfixed=0)
    assert_lands(repo, f"{reviewed}..{'0' * 40}", False)


def test_round_sends_a_final_fix_on_a_rewritten_branch_to_a_re_review(repo, gh):
    built(repo)
    write_files(repo, {"a.txt": "reviewed\n"})
    commit_all(repo, "reviewed")
    amend = lambda: git("commit", "-q", "--amend", "-m", "reviewed, reworded", cwd=repo)  # noqa: E731
    assert_lands(repo, lows_and_final_fix(gh, repo, {"a.txt": "x\n"}, between=amend), False)


def test_round_sends_a_final_fix_to_a_re_review_when_git_cannot_read_the_attributes_of_the_reviewed_commit(repo, gh, tmp_path, monkeypatch):
    built(repo)
    old = tmp_path / "oldgit"
    old.mkdir()
    (old / "git").write_text(f"#!/bin/sh\n[ \"$1\" = check-attr ] && {{ echo 'error: unknown option `source=...`' >&2; exit 129; }}\nexec {shutil.which('git')} \"$@\"\n")
    (old / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{old}{os.pathsep}{os.environ['PATH']}")
    assert_lands(repo, lows_and_final_fix(gh, repo, {"a.txt": "x\n"}), False)


def test_round_fetches_a_final_fix_it_does_not_have(repo, gh, tmp_path):
    run("new", "a", "--title", "A", cwd=repo)
    (repo / "a.txt").write_text("a\n")
    commit_all(repo, "build")
    add_remote(repo, tmp_path / "remote.git")
    worker = tmp_path / "worker"
    git("clone", "-q", str(tmp_path / "remote.git"), str(worker), cwd=tmp_path)
    git("config", "user.email", "dev@example.com", cwd=worker)
    git("config", "user.name", "Dev", cwd=worker)
    fix_range = lows_and_final_fix(gh, worker, {"a.txt": "x\n"})
    git("push", "-q", "origin", "HEAD:a", cwd=worker)
    assert parsed(run("round", "a", cwd=repo).stdout)["unreviewed"] == fix_range


def test_round_sends_the_users_own_review_to_a_fix_even_past_the_round_cap(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    gh.comment(number, f"<!-- sdd-review pr={number} round=6 commit=c findings=0/0/1/0 source=user -->\n\nThe user's review.")
    assert parsed(run("round", "a", cwd=repo).stdout)["next"] == "fix"


def test_round_prints_its_lines_in_order_and_leaves_out_what_does_not_apply(repo, gh):
    run("new", "a", "--title", "A", "--light", cwd=repo)
    number = gh.pr("a", 12)
    r1 = gh.review(number, 1, "c1", "0/0/1/0")
    d1 = gh.decisions(number, 1, r1, "c2")
    r2 = gh.review(number, 2, "c3", "0/1/0/0")
    assert run("round", "a", cwd=repo).stdout == (
        f"pr: 12\nround: 2\nnext: fix\nagent: fresh\nmodel: default\nescalate: 2\nreviews: {r1} {r2}\ndecisions: {d1}\nrules: dispatch.md\n")
    d2 = gh.decisions(number, 2, r2, "c4")
    assert run("round", "a", cwd=repo).stdout == (
        f"pr: 12\nround: 3\nnext: review\nagent: fresh\nmodel: default\nreviews: {r1} {r2}\ndecisions: {d1} {d2}\nrange: c3..c4\nrules: dispatch.md\n")
    assert run("round", "a", cwd=repo).stdout.count("\n") == 9


def test_round_sends_a_fix_whose_finding_came_in_the_prompt_past_the_cap_to_review_not_to_the_user(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    r6 = gh.review(number, 6, "c1", "0/0/0/1")  # its final fix landed, then a failed check came in
    gh.comment(number, f"<!-- sdd-decisions pr={number} round=6 review={r6} commit=c2 source=prompt -->\n\nFixed the failed check.")
    assert parsed(run("round", "a", cwd=repo).stdout)["next"] == "review"


def test_round_sends_a_fix_whose_finding_came_in_the_prompt_to_review_even_after_a_clean_review(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    r1 = gh.review(number, 1, "c1", "0/0/0/0")
    gh.comment(number, f"<!-- sdd-decisions pr={number} round=1 review={r1} commit=c2 source=prompt -->\n\nFixed the failed check.")
    assert parsed(run("round", "a", cwd=repo).stdout)["next"] == "review"
    assert parsed(run("round", "a", cwd=repo).stdout)["range"] == "c1..c2"


def test_round_json_carries_the_last_reviews_risk_once_it_says_approve(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    r1 = gh.review(number, 1, "c1", "0/0/1/0", risk="high")
    out = json.loads(run("round", "a", "--json", cwd=repo).stdout)
    assert out == {"pr": 12, "round": 1, "next": "fix", "agent": "fresh", "model": "default", "reviews": str(r1), "rules": "dispatch.md"}
    d1 = gh.decisions(number, 1, r1, "c2")
    r2 = gh.review(number, 2, "c3", "0/0/0/0", risk="medium")
    out = json.loads(run("round", "a", "--json", cwd=repo).stdout)
    assert (out["next"], out["risk"], out["reviews"], out["decisions"]) == ("approve", "medium", f"{r1} {r2}", str(d1))
    assert "risk: medium\n" in run("round", "a", cwd=repo).stdout
    gh.clear_comments()
    gh.review(number, 1, "c1", "0/0/0/0")  # a review posted before reviews rated risk in the marker
    assert "risk" not in json.loads(run("round", "a", "--json", cwd=repo).stdout)


def test_round_json_unions_the_areas_of_all_the_reviews_once_it_says_approve(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    r1 = gh.review(number, 1, "c1", "0/0/1/0", areas="web/ui/forms,backend/api")
    assert "areas" not in json.loads(run("round", "a", "--json", cwd=repo).stdout)  # next is fix
    gh.decisions(number, 1, r1, "c2")
    gh.review(number, 2, "c3", "0/0/0/0", areas="backend/api,backend")  # a re-review names the areas of its fix range only
    assert json.loads(run("round", "a", "--json", cwd=repo).stdout)["areas"] == ["backend", "backend/api", "web/ui/forms"]
    assert "areas: backend,backend/api,web/ui/forms\n" in run("round", "a", cwd=repo).stdout


def test_round_has_no_areas_when_the_last_review_has_no_areas_field(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    r1 = gh.review(number, 1, "c1", "0/0/1/0", areas="web/ui")
    gh.decisions(number, 1, r1, "c2")
    gh.review(number, 2, "c3", "0/0/0/0")
    assert "areas" not in json.loads(run("round", "a", "--json", cwd=repo).stdout)
    assert "areas" not in run("round", "a", cwd=repo).stdout


def test_round_gives_an_empty_list_when_the_reviews_diff_fits_no_area(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    gh.review(number, 1, "c1", "0/0/0/0", areas="")
    assert json.loads(run("round", "a", "--json", cwd=repo).stdout)["areas"] == []
    assert "areas:\n" in run("round", "a", cwd=repo).stdout


@pytest.mark.parametrize("areas", ["web/ui, backend/api", " web/ui", "web/ui,,backend/api", "web/ui,"])
def test_round_fails_on_areas_it_would_read_cut_short(repo, gh, areas):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", 12)
    review = gh.review(number, 1, "c1", "0/0/0/0", areas=areas)
    assert f"comment {review}: the sdd-review marker's areas={areas} must be <area>,<area>" in fails("round", "a", cwd=repo)


def test_list_ready_and_questions_print_json_for_scripts(repo):
    run("spec", "store", "--title", "Store", cwd=repo)
    run("new", "a", "--title", "A", "--spec", "store", "--needs", "user", "--areas", "web/ui", "--user-review", "the layout", cwd=repo)
    run("new", "b", "--title", "B", "--after", "a", "--light", cwd=repo)
    run("new", "t", "--title", "T", "--after", "b", cwd=repo)
    fill_question(Path(run("ask", "q", "--title", "Q", "--task", "b", "--blocks", "b", cwd=repo).stdout.strip()))
    listed = {t["slug"]: t for t in json.loads(run("list", "--json", cwd=repo).stdout)}
    assert listed["a"] == {"slug": "a", "state": "todo", "date": None, "title": "A", "claimed": "", "areas": ["web/ui"], "after": [],
                           "spec": ["store"], "uses": [], "needs": ["user"], "worker": "", "user_review": "the layout"}
    assert (listed["b"]["areas"], listed["b"]["after"], listed["b"]["worker"], listed["b"]["user_review"]) == ([], ["a"], "light", "")
    assert json.loads(run("ready", "--json", cwd=repo).stdout) == {
        "cycle": None, "ready": [{"slug": "a", "state": "todo", "title": "A", "behind": 2, "needs": ["user"], "worker": "", "user_review": "the layout"}]}
    toward = json.loads(run("ready", "--for", "t", "--json", cwd=repo).stdout)
    assert (toward["target"], toward["done"], toward["closure"]) == ("t", False, ["a", "b", "t"])
    assert toward["stuck"] == {"a": ["needs user"], "b": ["question q"]}
    assert [(r["chain"], r["user_review"]) for r in toward["ready"]] == [(3, "the layout")]
    [question] = json.loads(run("questions", "--json", cwd=repo).stdout)
    assert question.pop("asked")
    assert question == {"slug": "q", "state": "open", "deferred": False, "title": "Q", "tasks": ["b"], "blocks": ["b"]}


def test_round_asks_a_light_task_to_escalate_only_the_first_time(repo, tmp_path, gh):
    claimed_light_tasks(repo, tmp_path, "a", "b", plain=["p"])
    for slug, number in (("a", 1), ("b", 2), ("p", 3)):
        gh.pr(slug, number)
        gh.review(number, 1, "c1", "0/0/1/0")
    assert parsed(run("round", "a", cwd=repo).stdout)["escalate"] == "1"
    assert "escalate" not in parsed(run("round", "p", cwd=repo).stdout)

    run("escalate", "a", "--round", 1, cwd=repo)
    out = parsed(run("round", "a", cwd=repo).stdout)
    assert out["next"] == "fix" and out["model"] == "default" and "escalate" not in out

    gh.pr("b", 2)
    gh.review(2, 2, "c2", "0/0/0/2")  # lows only: the resumed worker keeps its model, nothing is escalated
    out = parsed(run("round", "b", "--pr", 2, cwd=repo).stdout)
    assert out["next"] == "final-fix" and "model" not in out and "escalate" not in out


def test_round_names_the_stronger_model_even_for_a_light_task_that_reaches_round_four(repo, gh):
    run("new", "a", "--title", "A", "--light", cwd=repo)
    gh.review(gh.pr("a"), 4, "c1", "0/0/1/0")
    out = parsed(run("round", "a", cwd=repo).stdout)
    assert out["next"] == "fix" and out["model"] == "stronger"


def test_round_takes_the_pr_number_without_looking_for_the_branch(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("elsewhere", 31)
    gh.review(number, 1, "c1", "0/0/0/0")
    out = parsed(run("round", "a", "--pr", 31, cwd=repo).stdout)
    assert out["pr"] == "31" and out["next"] == "approve"
    assert not any(call[:2] == ["pr", "list"] for call in gh.calls())
    assert "no open PR with head branch a" in fails("round", "a", cwd=repo)


def test_round_reads_only_comments_whose_first_line_is_a_marker_across_pages(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a")
    gh.comment(number, "Looks good to me.")
    gh.comment(number, "Quoting it: <!-- sdd-review pr=7 round=3 commit=x findings=0/0/0/0 outside=0 -->")
    gh.comment(number, "intro\n<!-- sdd-review pr=7 round=3 commit=x findings=0/0/0/0 outside=0 -->")
    r1 = gh.review(number, 1, "c1", "0/0/1/0")
    gh.comment(number, "ack")
    d1 = gh.decisions(number, 1, r1, "c2")
    r2 = gh.review(number, 2, "c3", "0/0/0/0")
    out = parsed(run("round", "a", cwd=repo).stdout)
    assert (out["round"], out["next"], out["reviews"], out["decisions"]) == ("2", "approve", f"{r1} {r2}", str(d1))


def test_round_fails_on_what_it_cannot_read(repo, gh, monkeypatch, tmp_path):
    run("new", "a", "--title", "A", cwd=repo)
    assert "none of the git remotes" in fails("round", "a", cwd=repo)  # gh offline

    number = gh.pr("a")
    old = gh.comment(number, f"<!-- sdd-review pr={number} round=1 commit=c1 -->\n\nPosted before the counts.")
    assert f"comment {old}: the sdd-review marker has no findings=" in fails("round", "a", cwd=repo)

    gh.clear_comments()
    gh.review(number, 2, "c2", "1/2")
    assert "must be <critical>/<high>/<medium>/<low>" in fails("round", "a", cwd=repo)

    gh.clear_comments()
    bad = gh.comment(number, "<!-- sdd-decisions pr=7 round=x review=1 commit=c -->")
    assert f"comment {bad}: the sdd-decisions marker's round=x isn't a number" in fails("round", "a", cwd=repo)

    gh.clear_comments()
    orphan = gh.decisions(number, 3, 99, "c9")
    assert f"comment {orphan}: no sdd-review comment for the sdd-decisions marker's round 3" in fails("round", "a", cwd=repo)
    assert "unknown task" in fails("round", "zzz", "--pr", number, cwd=repo)

    bare = tmp_path / "nogh"
    bare.mkdir()
    (bare / "python3").symlink_to(sys.executable)  # not a pyenv shim, which needs bash on PATH
    (bare / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(bare))
    assert "`gh` not found" in fails("round", "a", cwd=repo)


def test_round_names_the_installed_dispatch_rules(repo, gh, tmp_path):
    run("new", "a", "--title", "A", cwd=repo)
    gh.pr("a")
    installed = tmp_path / "installed"
    (installed / "bin").mkdir(parents=True)
    (installed / "docs/sdd").mkdir(parents=True)
    shutil.copy(TASKS, installed / "bin/sdd")
    shutil.copytree(LIB / "sdd", installed / "lib/sdd")
    r = subprocess.run([str(installed / "bin/sdd"), "round", "a"], cwd=repo, capture_output=True, text=True)
    assert parsed(r.stdout)["rules"] == "dispatch.md", r.stderr
    (installed / "docs/sdd/dispatch.md").write_text("Rules.\n")
    r = subprocess.run([str(installed / "bin/sdd"), "round", "a"], cwd=repo, capture_output=True, text=True)
    assert parsed(r.stdout)["rules"] == str(installed / "docs/sdd/dispatch.md"), r.stderr


# --- the context a fix worker and a re-reviewer get in one call ----------------------------


def test_brief_fix_adds_the_pr_description_and_the_latest_review(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    number = gh.pr("a", 12, body="Adds A.\n\nCloses nothing.")
    gh.review(number, 1, "oldsha", "0/0/1/0", text="Round one: rename it.")
    latest = gh.review(number, 2, head, "0/1/0/0", text="Round two: fix the bound.")

    out = run("brief", "a", "--fix", cwd=repo).stdout
    plain = run("brief", "a", cwd=repo).stdout
    assert out.split("\n\n=== PR #12 description\n\n")[0].split("\n\n=== ", 1)[1].rstrip("\n") == plain.split("\n\n=== ", 1)[1].rstrip("\n")  # the brief, then the PR's parts
    description, review = out.split("\n\n=== PR #12 description\n\n")[1].split(f"\n\n=== latest review: comment {latest}\n\n")
    assert description == "Adds A.\n\nCloses nothing."
    assert review.startswith(f"<!-- sdd-review pr=12 round=2 commit={head} ") and review.rstrip().endswith("Round two: fix the bound.")
    assert "Round one" not in out
    toc = out.split("\n\n=== ", 1)[0].splitlines()
    assert toc[-2].endswith("PR #12 description") and toc[-1].endswith(f"latest review: comment {latest}")
    assert run("brief", "a", "--fix", cwd=repo).stdout == out  # the same call again, the same brief

    short = gh.review(number, 3, head[:7], "0/0/1/0")
    assert f"latest review: comment {short}" in run("brief", "a", "--fix", cwd=repo).stdout


def test_brief_fix_needs_the_review_of_the_checked_out_commit(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    assert "none of the git remotes" in fails("brief", "a", "--fix", cwd=repo)
    number = gh.pr("a")
    assert "no sdd-review comment" in fails("brief", "a", "--fix", cwd=repo)
    gh.review(number, 1, "0123abc", "0/0/1/0")
    err = fails("brief", "a", "--fix", cwd=repo)
    assert "0123abc" in err and head in err
    fails("brief", "a", "--fix", "--review", cwd=repo)
    gh.comment(number, "<!-- sdd-review pr=7 round=2 findings=0/0/1/0 -->")
    assert "the sdd-review marker has no commit=" in fails("brief", "a", "--fix", cwd=repo)


def test_brief_fix_too_long_to_print_goes_to_a_file_like_any_brief(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    number = gh.pr("a", body="y" * 30_000)
    gh.review(number, 1, git("rev-parse", "HEAD", cwd=repo), "0/0/1/0")
    out = run("brief", "a", "--fix", cwd=repo).stdout
    toc, note = out.rstrip().split("\n\n")
    path = Path(note.rsplit(" ", 1)[1])
    try:
        assert "PR #7 description" in toc and "y" * 30_000 in path.read_text() and "latest review: comment" in path.read_text()
    finally:
        path.unlink()


def test_brief_review_adds_the_earlier_reviews_decisions_and_the_fixes_range(repo, gh):
    run("new", "a", "--title", "A", cwd=repo)
    first = run("brief", "a", "--review", cwd=repo)
    assert "no earlier reviews read" in first.stderr  # gh offline: the first review needs nothing from the PR

    number = gh.pr("a")
    assert run("brief", "a", "--review", cwd=repo).stdout == first.stdout  # a PR with no markers yet
    gh.comment(number, "Thanks!")
    r1 = gh.review(number, 1, "c1", "0/0/1/0", text="Round one findings.")
    d1 = gh.decisions(number, 1, r1, "c2", text="Round one decisions.")
    out = run("brief", "a", "--review", cwd=repo).stdout
    tail = out.split("\n\n=== sdd-review comment ", 1)[1]
    assert tail.startswith(f"{r1}\n\n<!-- sdd-review pr=7 round=1 commit=c1 ") and "Thanks!" not in out
    assert tail.index("Round one findings.") < tail.index(f"=== sdd-decisions comment {d1}") < tail.index("Round one decisions.")
    assert tail.rstrip().endswith("=== fixes since the last review (git diff range)\n\nc1..c2")

    r2 = gh.review(number, 2, "c3", "0/0/0/0")  # the latest marker is a review again: no range to show
    out = run("brief", "a", "--review", cwd=repo).stdout
    assert out.index(f"sdd-review comment {r1}") < out.index(f"sdd-review comment {r2}") and "fixes since" not in out
    assert "fixes since" not in run("brief", "a", cwd=repo).stdout


# --- the package: snapshots, ports and running in process ------------------------------------


class CountingVcs:
    """Counts every call that reaches git or the filesystem, through whatever path it was reached."""

    def __init__(self, vcs, calls=None):
        self.vcs, self.calls = vcs, [] if calls is None else calls

    @property
    def path(self):
        return self.vcs.path

    def for_path(self, path):
        return CountingVcs(self.vcs.for_path(path), self.calls)

    def __getattr__(self, name):
        def counted(*args, **kwargs):
            self.calls.append(name)
            return getattr(self.vcs, name)(*args, **kwargs)
        return counted


def query_everything(snapshot):
    """Everything the read-only commands take from a snapshot, as text."""
    data = sdd.project.Loaded(snapshot)
    return (sorted(snapshot.tasks), sorted(snapshot.questions), sorted(snapshot.ideas), sorted(snapshot.records), sorted(snapshot.specs),
            sorted(snapshot.graph.edges), snapshot.get("a").state, sdd.ops.blockers(snapshot), sdd.ops.brief_costs(data),
            sdd.ops.brief_parts(data, "a", review=True, full=True), snapshot.files.markdown())


@pytest.fixture
def planned(shared):
    """`shared` with one of each kind of file, all on main."""
    name = adr(shared, "store", "--title", "Store", "--areas", "backend")
    run("spec", "disk", "--title", "Disk", cwd=shared)
    run("link", "a", "--arch", name, "--spec", "disk", cwd=shared)
    run("idea", "later", "--title", "Later", cwd=shared)
    fill_question(Path(run("ask", "q", "--title", "Q", "--task", "a", "--blocks", "b", cwd=shared).stdout.strip()))
    run("doc", "new", "goal", cwd=shared)
    commit_all(shared, "plan more")
    git("push", "-q", "origin", "main", cwd=shared)
    return shared


def test_a_snapshot_answers_every_query_without_reaching_git_or_the_files_again(planned):
    vcs = CountingVcs(sdd.GitVcs(planned))
    project = sdd.Project.open(vcs)
    snapshot = project.snapshot()
    assert {"toplevel", "list_files", "read_file"} <= set(vcs.calls)
    vcs.calls.clear()
    first = query_everything(snapshot)
    (planned / "docs/tasks/todo/a.md").unlink()
    assert query_everything(snapshot) == first and vcs.calls == []
    assert "a" not in project.snapshot().tasks

    with pytest.raises(TypeError):
        snapshot.tasks["b"].meta["title"] = "Changed"
    with pytest.raises(TypeError):
        snapshot.tasks["c"] = snapshot.tasks["b"]
    assert snapshot.tasks["b"].meta["after"] == ("a",)


def test_a_snapshot_of_a_commit_reads_nothing_from_the_working_tree(planned):
    here = sdd.Project.open(sdd.GitVcs(planned))
    committed = query_everything(here.snapshot())
    run("idea", "new-one", "--title", "New", cwd=planned)
    for path in (planned / "docs").rglob("*.md"):
        path.write_text("Not what the commit has.\n")
    shutil.rmtree(planned / "docs/specs")
    vcs = CountingVcs(sdd.GitVcs(planned))
    snapshot = sdd.RevProject(sdd.Project.open(vcs), "origin/main").snapshot()
    assert not {"read_file", "is_file", "is_dir", "exists", "worktree_add"} & set(vcs.calls[vcs.calls.index("batch_read_blobs"):])
    assert query_everything(snapshot)[:-2] == committed[:-2] and sorted(query_everything(snapshot)[-1]) == sorted(committed[-1])


def test_a_malformed_file_only_fails_the_commands_that_read_its_kind(planned):
    (planned / "docs/ideas/open/later.md").write_text("no frontmatter\n")
    assert run("list", cwd=planned).stdout.startswith("a\t")
    assert run("brief", "a", cwd=planned).returncode == 0
    assert "later.md: missing frontmatter" in fails("ideas", cwd=planned)


def test_only_the_ports_run_git_or_gh():
    for module in (LIB / "sdd").glob("*.py"):
        commands = [n.elts[0].value for n in ast.walk(ast.parse(module.read_text()))
                    if isinstance(n, ast.List) and n.elts and isinstance(n.elts[0], ast.Constant)]
        assert bool({"git", "gh"} & set(commands)) == (module.name == "ports.py"), module


def test_the_adapters_have_what_the_protocols_ask_for(repo):
    assert isinstance(sdd.GitVcs(repo), sdd.Vcs) and isinstance(sdd.GitHubHost(repo), sdd.Host)


def test_batch_read_blobs_leaves_out_what_the_commit_lacks_and_reads_lines_as_files_are_read(repo):
    (repo / "crlf.md").write_bytes("Café\r\nb\r\n".encode())
    (repo / "empty.md").write_text("")
    commit_all(repo)
    vcs = sdd.GitVcs(repo)
    assert vcs.batch_read_blobs("HEAD", ["gone.md", "crlf.md", "empty.md", "AGENTS.md"]) == {
        "crlf.md": vcs.read_file("crlf.md"), "empty.md": "", "AGENTS.md": vcs.read_file("AGENTS.md", rev="HEAD")}
    assert vcs.batch_read_blobs("HEAD", []) == {}


def test_local_mode_is_read_from_any_worktree_of_the_clone(repo, tmp_path):
    other = tmp_path / "other"
    git("worktree", "add", "-q", "--detach", str(other), cwd=repo)
    assert run("root", cwd=other).stdout == f"{other / 'docs'}\nmode: shared\n"
    run("init", "--local", tmp_path / "data", cwd=repo)
    assert run("root", cwd=other).stdout == f"{tmp_path / 'data'}\nmode: local\n"


def test_a_command_runs_in_the_given_directory_wherever_the_process_is(planned, tmp_path, monkeypatch):
    code = planned / "src"
    code.mkdir()
    gone = "2020-01-01-gone"  # kept out of a literal citation, which this repo's `sdd validate` would warn about
    (code / "limits.py").write_text(f"# Kept (adr: {gone})\n")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    commands = [["root"], ["validate"], ["config"], ["--dir", "../docs", "list"], ["context", "--path", "limits.py"], ["context", "--path", "gone.py"],
                ["doc", "check"], ["show", "a"], ["--main", "ready"], ["--dir", "gone", "root"]]
    monkeypatch.chdir(code)
    there = [sdd.cli.invoke(c) for c in commands]
    monkeypatch.chdir(unrelated)
    argv = list(sys.argv)
    assert [sdd.cli.invoke(c, cwd=code) for c in commands] == there
    assert (os.getcwd(), sys.argv) == (str(unrelated), argv)
    assert f"warning: limits.py:1: cites adr: {gone}" in there[1].stdout
    assert gone in there[4].stdout and there[5].returncode == there[9].returncode == 1

    run("init", "--local", "../data", cwd=code)
    run("--dir", "../more", "init", cwd=code)
    assert run("root", cwd=code).stdout == f"{planned / 'data'}\nmode: local\n" and (planned / "more/tasks/todo").is_dir()
    assert list(unrelated.iterdir()) == []


@pytest.mark.parametrize("raised, expected", [
    (SystemExit(None), (0, "", "")), (SystemExit(3), (3, "", "")), (SystemExit("why"), (1, "", "why\n")),
    (sdd.Error("no"), (1, "", "sdd: no\n")), (sdd.Unreachable("offline"), (75, "", "sdd: offline\n"))])
def test_invoke_returns_an_exit_code_whatever_the_command_raises(repo, monkeypatch, raised, expected):
    def command(*args):
        raise raised
    monkeypatch.setattr(sdd.cli, "run_spec", command)
    assert sdd.cli.invoke(["root"], cwd=repo) == expected


def test_invoke_uses_the_vcs_and_host_it_is_given(shared, tmp_path):
    class Host:
        def pr_find(self, branch):
            return [4, 5]

    vcs = CountingVcs(sdd.GitVcs(shared))
    assert sdd.cli.invoke(["root"], vcs=vcs).stdout == f"{shared / 'docs'}\nmode: shared\n" and vcs.calls
    assert sdd.cli.invoke(["root"], cwd=tmp_path, vcs=vcs).returncode == 1
    assert sdd.cli.invoke(["host", "pr-find", "a"], vcs=vcs, host=Host()).stdout == "4\n5\n"
    assert "several open PRs have head branch a: #4, #5" in sdd.cli.invoke(["round", "a"], vcs=vcs, host=Host()).stderr


def test_the_agent_section_links_where_sdd_comes_from_not_the_repo_it_is_in(tmp_path):
    repo = init_repo(tmp_path / "r")
    git("remote", "add", "origin", "git@github.com:someone/else.git", cwd=repo)
    run("init", cwd=repo)
    tooling = subprocess.run(["git", "remote", "get-url", "origin"], cwd=FEATURE, capture_output=True, text=True).stdout.strip()
    section = (repo / "AGENTS.md").read_text()
    assert "someone/else" not in section
    assert ("installed from https://" if tooling.startswith(("https://", "git@")) else "installed") in section


def test_host_bodies_are_read_where_the_command_runs(repo, gh):
    gh.online()
    (repo / "body.md").write_bytes("Café.\r\n\nTwo.\n".encode())
    assert run("host", "pr-create", "main", "a", "Title", "body.md", cwd=repo).stdout == "https://github.com/o/r/pull/9\n"
    assert gh.load()["prs"]["a"] == [[9, "Café.\n\nTwo.\n"]]  # the fake reads lines as text does
    assert "can't read gone.md" in fails("host", "pr-create", "main", "a", "Title", "gone.md", cwd=repo)


def test_start_branch_waits_for_the_claim_as_long_as_the_retries_say(shared, monkeypatch):
    waits = []
    monkeypatch.setattr(sdd.cli.time, "sleep", waits.append)
    monkeypatch.setenv("SDD_RETRY_SECONDS", "0.25,9")
    vcs = sdd.GitVcs(shared)
    with pytest.raises(sdd.Error, match="doesn't have the claim"):
        sdd.cli.start_branch(vcs, "a", sdd.Project.open(vcs))
    assert waits == [0.25, 0.25]


# --- the executable ------------------------------------------------------------------------


def execute(*args, cwd, script=TASKS, env=None):
    return subprocess.run([sys.executable, str(script), *map(str, args)], cwd=cwd, env={**os.environ, **(env or {})},
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)


def test_the_executable_prints_and_exits_as_invoke_does(shared, gh):
    gh.online()
    gh.down("pr view", -1)
    for args, code in ((["ready"], 0), (["show", "nope"], 1), (["nope"], 2), (["host", "pr-state", "9"], 75)):
        r = execute(*args, cwd=shared)
        assert (r.returncode, r.stdout, r.stderr) == run(*args, cwd=shared, check=False) and r.returncode == code
    assert subprocess.run([str(TASKS), "root"], cwd=shared, capture_output=True).returncode == 0


def test_orchestrate_is_handed_to_its_own_executable(repo):
    for r in (execute("orchestrate", "status", "--help", cwd=repo), run("orchestrate", "status", "--help", cwd=repo)):
        assert r.returncode == 0 and "usage: sdd orchestrate status" in r.stdout
    assert execute("orchestrate", "nope", cwd=repo).returncode == run("orchestrate", "nope", cwd=repo, check=False).returncode == 2
    assert "drop --dir" in fails("--dir", "docs", "orchestrate", "status", cwd=repo)


def test_an_installed_copy_runs_its_own_lib_whatever_pythonpath_says(repo, tmp_path):
    rendered = tmp_path / ".rendered"
    shutil.copytree(FEATURE / "bin", rendered / "bin")
    (rendered / "lib/sdd").mkdir(parents=True)
    (rendered / "lib/sdd/__init__.py").write_text("")
    (rendered / "lib/sdd/cli.py").write_text("def main():\n    print('installed')\n")
    link = tmp_path / "sdd"
    link.symlink_to(rendered / "bin/sdd")
    for script in (rendered / "bin/sdd", link):
        assert execute("root", cwd=repo, script=script, env={"PYTHONPATH": str(LIB)}).stdout == "installed\n"
    assert execute("root", cwd=repo, env={"PYTHONPATH": str(rendered / "lib")}).stdout == f"{repo / 'docs'}\nmode: shared\n"
