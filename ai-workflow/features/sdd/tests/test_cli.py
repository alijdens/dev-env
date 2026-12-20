"""`sdd.cli`'s declarative layer: how each `CommandSpec` maps the command line to its `sdd.ops` function and back, and what
only real git and processes show (the GitHub host's `gh` calls, the process's directory, the executable). What the
commands do is test_sdd.py's."""
import argparse
import ast
import builtins
import contextlib
import inspect
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import sdd  # noqa: E402
import sdd.cli  # noqa: E402
import sdd.ops  # noqa: E402
from sdd import orchestrate as so  # noqa: E402
from sdd import orchestrate_cli  # noqa: E402
from sdd.cli import COMMANDS, CONTEXT_PARAMS, ArgSpec, CommandSpec  # noqa: E402


FEATURE = Path(__file__).resolve().parents[1]
TASKS = FEATURE / "bin" / "sdd"
LIB = FEATURE / "lib" / "sdd"
CLI_ONLY = {"orchestrate"}  # runs the sdd-orchestrate executable: callers import its library instead


def test_every_command_is_declared():
    commands = sdd.cli.build_parser()._subparsers._group_actions[0].choices
    assert len(commands) == 46 and list(commands) == [spec.name for spec in COMMANDS]
    assert all(s._defaults["declared"].name == name for name, s in commands.items())


@pytest.mark.parametrize("spec", COMMANDS, ids=lambda s: s.name)
def test_every_command_binds_to_its_ops_function(spec):
    params = inspect.signature(spec.fn).parameters
    given = [a.param for a in spec.args] + [k for k, _ in spec.fixed_kwargs] + [k for k, _ in spec.env_kwargs]
    assert spec.fn.__module__.startswith("sdd.ops.") or spec.name in CLI_ONLY
    assert len(given) == len(set(given)) and set(given) <= set(params) and not set(given) & set(CONTEXT_PARAMS)
    required = {n for n, p in params.items() if p.default is inspect.Parameter.empty}
    assert required <= set(given) | set(CONTEXT_PARAMS)
    assert all(a.default is None or isinstance(a.default, (str, int, tuple)) for a in spec.args)


def test_no_op_or_parameter_shadows_a_builtin():
    names = set(sdd.ops.__all__) | {p for spec in COMMANDS for p in inspect.signature(spec.fn).parameters}
    assert not {n for n in names if hasattr(builtins, n)}


FORBIDDEN = {("sys", "exit"), ("os", "getcwd"), ("sys", "argv")}


def leaks(source):
    """What in `source` parses arguments, prints, exits or reads the process's directory or arguments."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name == "argparse"]
        elif isinstance(node, ast.ImportFrom):
            found += [f"{node.module}.{a.name}" for a in node.names if node.module == "argparse" or (node.module, a.name) in FORBIDDEN]
        elif isinstance(node, ast.Name) and node.id == "print":
            found.append("print")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (node.value.id, node.attr) in FORBIDDEN:
            found.append(f"{node.value.id}.{node.attr}")
    return found


@pytest.mark.parametrize("source, found", [("import argparse", ["argparse"]), ("from argparse import ArgumentParser", ["argparse.ArgumentParser"]),
                                           ("print(1)", ["print"]), ("f = print", ["print"]), ("import sys\nsys.exit(1)", ["sys.exit"]),
                                           ("import os\nos.getcwd()", ["os.getcwd"]), ("from os import getcwd", ["os.getcwd"]),
                                           ("import sys\nx = sys.argv[1:]", ["sys.argv"]), ("out.write(text)", [])])
def test_leaks_are_found(source, found):
    assert leaks(source) == found


def test_the_domain_never_parses_prints_exits_or_reads_the_process_cwd_or_arguments():
    files = [*sorted((LIB / "ops").rglob("*.py")), LIB / "project.py"]
    found = {str(f.relative_to(LIB)): leaks(f.read_text()) for f in files}
    assert len(found) > 2 and {f: x for f, x in found.items() if x} == {}


def values(argv):
    ns = sdd.cli.build_parser().parse_args(argv)
    return {a.param: a.value(ns) for a in ns.declared.args}


def test_repeat_parses_on_the_cached_parser_never_leak_state():
    assert sdd.cli.build_parser() is sdd.cli.build_parser()
    assert values(["context", "--area", "a", "--area", "b"])["area"] == ["a", "b"]
    values(["context"])["area"].append("kept by the caller")
    assert values(["context"]) == {"area": [], "grep": [], "path": []}
    assert values(["cost", "--top", "3"])["top"] == 3 and values(["cost"]) == {"area": [], "top": 15}
    assert values(["questions", "--all", "--task", "t"])["include_all"] and values(["questions"]) == {
        "task": None, "arch": None, "rule": None, "include_all": False, "since": None, "stale": False}
    assert values(["list"]) == {"state": None} and values(["ready"]) == {"target": None}


def test_set_tells_options_left_out_from_options_given_empty():
    assert values(["set", "x"]) == {"name": "x", "as_": None, "title": None, "areas": None, "user_review": None}
    assert values(["set", "x", "--areas", "--user-review"]) == {"name": "x", "as_": None, "title": None, "areas": [], "user_review": sdd.ops.CLEAR}
    assert values(["set", "x", "--areas", "a", "--areas", "b", "--user-review", "t"])["areas"] == ["a", "b"]


@pytest.mark.parametrize("argv, main", [(["--main", "blockers"], True), (["blockers", "--main"], True), (["blockers"], False),
                                        (["--main", "ready"], True)])
def test_main_after_the_command_does_not_clobber_the_global_flag(argv, main):
    assert sdd.cli.build_parser().parse_args(argv).main is main


def test_json_is_taken_by_the_commands_that_print_it_with_their_own_help():
    commands = sdd.cli.build_parser()._subparsers._group_actions[0].choices
    taking = {name: next(a.help for a in s._actions if "--json" in a.option_strings) for name, s in commands.items()
              if "--json" in s._option_string_actions}
    assert set(taking) == {"config", "list", "ready", "round", "questions", "blockers"}
    assert len(set(taking.values())) == len(taking) and all(h.startswith("print ") for h in taking.values())


@pytest.mark.parametrize("argv, code, err", [
    (["brief", "a", "--review", "--fix"], 2, "argument --fix: not allowed with argument --review"),
    (["ready", "--bogus"], 2, "unrecognized arguments: --bogus"),
    (["--main", "root"], 1, f"sdd: {sdd.cli.MAIN_ONLY}\n"),
    (["--main", "doc", "new", "goal"], 1, f"sdd: {sdd.cli.MAIN_ONLY}\n"),
    (["--main", "new", "a", "--title", "A"], 1, f"sdd: {sdd.cli.MAIN_ONLY}\n"),
])
def test_refused_arguments_exit_with_their_code(tmp_path, argv, code, err):
    r = sdd.cli.invoke(argv, cwd=tmp_path)
    assert r.returncode == code and err in r.stderr and not r.stdout


@pytest.mark.parametrize("raised, expected", [
    (SystemExit(None), (0, "", "")), (SystemExit(3), (3, "", "")), (SystemExit("why"), (1, "", "why\n")),
    (sdd.Error("no"), (1, "", "sdd: no\n")), (sdd.Unreachable("offline"), (75, "", "sdd: offline\n"))])
def test_invoke_returns_an_exit_code_whatever_the_command_raises(tmp_path, monkeypatch, raised, expected):
    def command(*args):
        raise raised
    monkeypatch.setattr(sdd.cli, "run_spec", command)
    assert sdd.cli.invoke(["root"], cwd=tmp_path) == expected


class Found:
    def __init__(self, warnings, data):
        self.warnings, self.data = warnings, data

    def json(self):
        return self.data


def found(slug, loud=False):
    return Found(["a warning", "another"] if loud else [], {"slug": slug})


SPEC = CommandSpec("found", found, (ArgSpec(("slug",), "slug"), ArgSpec(("--loud",), "loud", action="store_true")),
                   lambda r, out, err: out.write(f"text {r.data['slug']}\n"), json_help="print it", exit_code=lambda r: 1 if r.warnings else 0)


def run(loud, as_json):
    out, err = io.StringIO(), io.StringIO()
    ns = argparse.Namespace(dir=None, main=False, slug="a", loud=loud, json=as_json)
    return sdd.cli.run_spec(SPEC, ns, sdd.cli.Context(sdd.GitVcs(".")), out, err), out.getvalue(), err.getvalue()


def test_results_render_as_text_or_json_with_their_warnings_on_stderr_and_their_exit_code():
    assert run(loud=False, as_json=False) == (0, "text a\n", "")
    assert run(loud=True, as_json=False) == (1, "text a\n", "a warning\nanother\n")
    code, out, err = run(loud=True, as_json=True)
    assert (code, json.loads(out), err) == (1, {"slug": "a"}, "a warning\nanother\n")


def test_the_repo_and_the_host_are_reached_only_when_used(tmp_path):
    def op(code_repo, host, slug):
        return {"slug": slug} if slug != "reach" else {"slug": host.pr_find(slug)}

    spec = CommandSpec("op", op, (ArgSpec(("slug",), "slug"),), lambda r, out, err: out.write(f"{r['slug']}\n"))
    ctx = sdd.cli.Context(sdd.GitVcs(str(tmp_path)))  # not a repo: reaching it fails
    out = io.StringIO()
    assert sdd.cli.run_spec(spec, argparse.Namespace(dir=None, main=False, slug="a"), ctx, out, io.StringIO()) == 0 and out.getvalue() == "a\n"
    with pytest.raises(sdd.Error, match="not inside a git repository"):
        sdd.cli.run_spec(spec, argparse.Namespace(dir=None, main=False, slug="reach"), ctx, out, io.StringIO())


def test_the_data_host_runs_in_a_separate_data_repo_and_the_host_in_the_code_repo(tmp_path):
    code, data = (tmp_path / "code").resolve(), (tmp_path / "data").resolve()
    for repo in (code, data):
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, stdin=subprocess.DEVNULL)
    assert sdd.cli.invoke(["init", "../data"], cwd=code).returncode == 0
    hosts = sdd.cli.context_values(["host", "data_host"], sdd.cli.Context(sdd.GitVcs(str(code))), None)
    assert (hosts["host"].path, hosts["data_host"].path) == (str(code), str(data))


# --- on real git and processes: the GitHub host's `gh` calls, the process's directory, the executable -----------
# What the commands do is test_sdd.py's, on the swappable backend (adr: 2026-12-17-ports-and-dst-for-sdd-testing).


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
    prs = [{"number": n, "body": b, "state": state["views"].get(str(n), {}).get("state", "OPEN")}
           for n, b in state["prs"].get(args[args.index("--head") + 1], [])]
    print(json.dumps([p for p in prs if args[args.index("--state") + 1] in ("all", p["state"].lower())]))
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
        self.save({"offline": True, "prs": {}, "comments": {}, "calls": [], "views": {}, "down": {}})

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

    def calls(self):
        return self.load()["calls"]


FAKE_GH_CODE = compile(FAKE_GH, "gh", "exec")
SPAWN = subprocess.run


def spawn(command, *args, **kwargs):
    """`subprocess.run`, except that the fake `gh`, when it is the one on PATH, runs in this process."""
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


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """A `gh` on PATH, offline until the test gives it a PR, so no test reaches the real one."""
    bin_dir = tmp_path / "ghbin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(FAKE_GH.replace("#!/usr/bin/env python3", f"#!{sys.executable} -IS", 1))  # starts several times faster
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(tmp_path / "gh-state.json"))
    monkeypatch.setattr(sdd.ports.subprocess, "run", spawn)
    return FakeGh(tmp_path / "gh-state.json")


def sdd_run(*args, cwd, check=True):
    r = sdd.cli.invoke([*map(str, args)], cwd=cwd)
    assert not check or r.returncode == 0, f"sdd {' '.join(map(str, args))} failed:\n{r.stdout}{r.stderr}"
    return r


def fails(*args, cwd):
    r = sdd_run(*args, cwd=cwd, check=False)
    assert r.returncode != 0, f"expected failure, got:\n{r.stdout}"
    return r.stderr


@pytest.fixture
def git(make_backend):
    return make_backend("git")


@pytest.fixture
def repo(git, tmp_path):
    vcs = git.init(str(tmp_path / "repo"))
    sdd_run("init", cwd=vcs.path)
    vcs.commit_all("set up task workflow", ".")
    return tmp_path / "repo"


@pytest.fixture
def shared(git, repo, tmp_path):
    """`repo` with tasks a -> b, on a bare remote."""
    sdd_run("new", "a", "--title", "A", cwd=repo)
    sdd_run("new", "b", "--title", "B", "--after", "a", cwd=repo)
    vcs = sdd.GitVcs(str(repo))
    vcs.commit_all("plan", ".")
    git.add_remote(vcs, git.init(str(tmp_path / "remote.git"), bare=True))
    vcs.push("origin", "HEAD:refs/heads/main")
    return repo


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
    assert sdd_run("host", "pr-state", "12", cwd=repo).stdout == f"{state}\n"


def test_the_github_host_finds_a_branchs_closed_prs_only_when_asked(repo, gh):
    for number, state in ((12, "OPEN"), (13, "CLOSED"), (14, "MERGED")):
        gh.pr("a", number)
        data = gh.load()
        data["views"][str(number)] = {"state": state}
        gh.save(data)
    assert sdd_run("host", "pr-find", "a", cwd=repo).stdout == "12\n"
    assert sdd_run("host", "pr-find", "a", "unmerged", cwd=repo).stdout == "12\n13\n"
    assert "not 'closed'" in fails("host", "pr-find", "a", "closed", cwd=repo)


def test_the_github_host_merges_the_way_the_section_records(repo, gh):
    gh.pr("a", 12)
    sdd_run("host", "pr-merge", "12", "abc", cwd=repo)
    sdd_run("init", "--merge-method", "rebase", "--auto-merge", "yes", cwd=repo)
    sdd_run("host", "pr-merge", "12", cwd=repo)
    assert [c for c in gh.calls() if c[:2] == ["pr", "merge"]] == [["pr", "merge", "12", "--squash", "--match-head-commit", "abc"],
                                                                   ["pr", "merge", "12", "--rebase", "--auto"]]


def test_the_orchestrate_commands_reach_git_the_run_store_and_the_github_host_by_default(shared, gh, monkeypatch, capsys):
    sdd_run("init", "--merge-method", "rebase", "--auto-merge", "yes", cwd=shared)
    (shared / "docs/tasks/in-progress").mkdir(exist_ok=True)
    (shared / "docs/tasks/todo/a.md").rename(shared / "docs/tasks/in-progress/a.md")
    vcs = sdd.GitVcs(str(shared))
    vcs.commit_all("claim a, set how PRs merge", ".")
    vcs.push("origin", "HEAD:refs/heads/main")
    gh.pr("a", 12)
    monkeypatch.chdir(shared)
    monkeypatch.setattr(orchestrate_cli, "detach", lambda cmd, cwd, log: 4242)
    for argv in (["start", "--detach", "--ui-port", "0", "--run", "r", "a"], ["claims", "--json"]):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", *argv])
        orchestrate_cli.main()
    assert [(r["slug"], r["pr"]) for r in json.loads(capsys.readouterr().out.splitlines()[-1])] == [("a", 12)]
    assert (shared / ".git/sdd-orchestrate/r/run.json").is_file()
    orchestrate_cli.PORTS.host(vcs).pr_merge(12)
    assert gh.calls()[-1] == ["pr", "merge", "12", "--rebase", "--auto"]


def test_the_github_host_tries_a_refused_merge_again_only_while_the_pr_reads_as_open(repo, gh):
    gh.pr("a", 12)
    gh.view(12, {"state": "OPEN", "mergeStateStatus": "UNKNOWN"})  # GitHub hasn't computed mergeability yet
    data = gh.load()
    data["refuse"] = 1
    gh.save(data)
    sdd_run("host", "pr-merge", "12", cwd=repo)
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
    assert sdd_run("host", "pr-state", "9", cwd=repo).stdout == "merged\n"  # through both retries
    assert [c[:3] for c in gh.calls()] == [["pr", "view", "9"]] * 3
    gh.down("pr view", -1)
    r = sdd_run("host", "pr-state", "9", cwd=repo, check=False)
    assert r.returncode == 75 and "out of reach after retrying" in r.stderr
    gh.down("pr view", 0)
    gh.clear_calls()
    r = sdd_run("host", "pr-body", "10", cwd=repo, check=False)  # a request GitHub turned down isn't tried again
    assert r.returncode == 1 and len(gh.calls()) == 1


def test_the_github_host_says_when_gh_is_not_on_the_path(repo, gh, monkeypatch, tmp_path):
    sdd_run("new", "a", "--title", "A", cwd=repo)
    assert "none of the git remotes" in fails("round", "a", cwd=repo)  # gh offline
    bare = tmp_path / "nogh"
    bare.mkdir()
    (bare / "python3").symlink_to(sys.executable)  # not a pyenv shim, which needs bash on PATH
    (bare / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(bare))
    assert "`gh` not found" in fails("round", "a", cwd=repo)


def test_host_bodies_are_read_where_the_command_runs(repo, gh):
    gh.online()
    (repo / "body.md").write_bytes("Café.\r\n\nTwo.\n".encode())
    assert sdd_run("host", "pr-create", "main", "a", "Title", "body.md", cwd=repo).stdout == "https://github.com/o/r/pull/9\n"
    assert gh.load()["prs"]["a"] == [[9, "Café.\n\nTwo.\n"]]  # the fake reads lines as text does
    assert "can't read gone.md" in fails("host", "pr-create", "main", "a", "Title", "gone.md", cwd=repo)


def test_the_adapters_have_what_the_protocols_ask_for(repo):
    assert isinstance(sdd.GitVcs(repo), sdd.Vcs) and isinstance(sdd.GitHubHost(repo), sdd.Host)


def test_round_names_the_installed_dispatch_rules(repo, gh, tmp_path):
    sdd_run("new", "a", "--title", "A", cwd=repo)
    gh.pr("a")
    installed = tmp_path / "installed"
    (installed / "bin").mkdir(parents=True)
    (installed / "docs/sdd").mkdir(parents=True)
    shutil.copy(TASKS, installed / "bin/sdd")
    shutil.copytree(LIB, installed / "lib/sdd")
    rules = lambda r: dict(line.split(": ", 1) for line in r.stdout.splitlines())["rules"]  # noqa: E731
    r = subprocess.run([str(installed / "bin/sdd"), "round", "a"], cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert rules(r) == "dispatch.md", r.stderr
    (installed / "docs/sdd/dispatch.md").write_text("Rules.\n")
    r = subprocess.run([str(installed / "bin/sdd"), "round", "a"], cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert rules(r) == str(installed / "docs/sdd/dispatch.md"), r.stderr


def test_a_command_runs_in_the_given_directory_wherever_the_process_is(shared, tmp_path, monkeypatch):
    code = shared / "src"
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

    sdd_run("init", "--local", "../data", cwd=code)
    sdd_run("--dir", "../more", "init", cwd=code)
    assert sdd_run("root", cwd=code).stdout == f"{shared / 'data'}\nmode: local\n" and (shared / "more/tasks/todo").is_dir()
    assert list(unrelated.iterdir()) == []


@pytest.mark.parametrize("times, code", [(2, 0), (3, 1)])
def test_a_fetch_that_cant_lock_its_ref_is_tried_again_and_fails_as_itself_once_retries_run_out(shared, tmp_path, monkeypatch, times, code):
    left, script = tmp_path / "fetches-to-fail", tmp_path / "gitbin" / "git"
    left.write_text("x\n" * times)
    script.parent.mkdir()
    script.write_text(f"""#!/bin/sh
if [ "$1" = fetch ] && [ -s "{left}" ]; then
  sed -i 1d "{left}"
  echo "error: cannot lock ref 'refs/remotes/origin/main': is at 0a1be5e but expected 7ed339c" >&2
  exit 1
fi
exec "{shutil.which('git')}" "$@"
""")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    sdd_run("new", "c", "--title", "C", cwd=shared)
    r = sdd_run("ship", "--title", "Plan", "--no-pr", cwd=shared, check=False)
    assert r.returncode == code and left.read_text() == ""
    assert ("cannot lock ref" in r.stderr) == bool(code)


def execute(*args, cwd, script=TASKS, env=None):
    return subprocess.run([sys.executable, str(script), *map(str, args)], cwd=cwd, env={**os.environ, **(env or {})},
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)


def test_the_executable_prints_and_exits_as_invoke_does(shared, gh):
    gh.online()
    gh.down("pr view", -1)
    for args, code in ((["ready"], 0), (["show", "nope"], 1), (["nope"], 2), (["host", "pr-state", "9"], 75)):
        r = execute(*args, cwd=shared)
        assert (r.returncode, r.stdout, r.stderr) == sdd_run(*args, cwd=shared, check=False) and r.returncode == code
    assert subprocess.run([str(TASKS), "root"], cwd=shared, capture_output=True, stdin=subprocess.DEVNULL).returncode == 0


def test_orchestrate_is_handed_to_its_own_executable(repo):
    for r in (execute("orchestrate", "status", "--help", cwd=repo), sdd_run("orchestrate", "status", "--help", cwd=repo)):
        assert r.returncode == 0 and "usage: sdd orchestrate status" in r.stdout
    assert execute("orchestrate", "nope", cwd=repo).returncode == sdd_run("orchestrate", "nope", cwd=repo, check=False).returncode == 2
    assert "drop --dir" in fails("--dir", "docs", "orchestrate", "status", cwd=repo)


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_orchestrate_help_is_the_drivers(repo, flag):
    for r in (execute("orchestrate", flag, cwd=repo), sdd_run("orchestrate", flag, cwd=repo)):
        # The `{start,...}` list is only the driver's: `sdd`'s own help for `orchestrate` starts the same way.
        assert r.returncode == 0 and r.stdout.startswith("usage: sdd orchestrate [-h]") and "{start,status," in r.stdout


@pytest.mark.parametrize("rest", [["--help"], ["--", "x"], ["-x", "--", "-h"], ["--dir", "docs", "--main"]])
def test_orchestrate_gets_its_arguments_unchanged(tmp_path, monkeypatch, rest):
    ran = []
    monkeypatch.setattr(sdd.cli.subprocess, "run", lambda command, **kw: ran.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
    sdd_run("orchestrate", *rest, cwd=tmp_path)
    assert ran[0][2:] == rest


def test_an_installed_copy_runs_its_own_lib_whatever_pythonpath_says(repo, tmp_path):
    rendered = tmp_path / ".rendered"
    shutil.copytree(FEATURE / "bin", rendered / "bin")
    (rendered / "lib/sdd").mkdir(parents=True)
    (rendered / "lib/sdd/__init__.py").write_text("")
    (rendered / "lib/sdd/cli.py").write_text("def main():\n    print('installed')\n")
    link = tmp_path / "sdd"
    link.symlink_to(rendered / "bin/sdd")
    for script in (rendered / "bin/sdd", link):
        assert execute("root", cwd=repo, script=script, env={"PYTHONPATH": str(FEATURE / "lib")}).stdout == "installed\n"
    assert execute("root", cwd=repo, env={"PYTHONPATH": str(rendered / "lib")}).stdout == f"{repo / 'docs'}\nmode: shared\n"


# --- sdd orchestrate: what only real processes show (the rest is test_orchestrate.py's) ---


@pytest.fixture
def git_world(make_backend, monkeypatch):
    """test_orchestrate.py's `World` on real git and files."""
    import test_orchestrate
    backend = make_backend("git")
    monkeypatch.setattr(test_orchestrate, "B", backend)
    monkeypatch.setenv("SDD_RETRY_SECONDS", "0")
    return test_orchestrate.World(backend)


def runs_sdd(args):
    words = [str(a) for a in args] if isinstance(args, (list, tuple)) else str(args).split()
    return any(os.path.basename(w) in ("sdd", "sdd-orchestrate") for w in words[:2])


def test_a_run_from_pick_through_a_fix_to_merge_starts_no_sdd_process(git_world, monkeypatch):
    world = git_world
    world.plan(("a",))
    world.runner.behaviours.update(review=[world.review("0/0/1/0", risk="medium"), world.review()], fix=world.fix())
    started, run = [], subprocess.run

    class Popen(subprocess.Popen):
        def __init__(self, args, *a, **kw):
            started.append(args)
            assert not runs_sdd(args), args
            super().__init__(args, *a, **kw)

    def guarded_run(args, *a, **kw):
        assert not runs_sdd(args), args
        return run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr(subprocess, "run", guarded_run)
    d = world.drive(world.driver())
    assert world.runner.roles() == ["worker", "review", "fix", "rereview"] and world.final(d) == {"a": "merged"}
    assert any(args[:2] == ["git", "push"] for args in started)  # the guard saw the driver's processes


def test_a_claude_runner_reads_a_report_holding_characters_that_split_lines_in_text(tmp_path):
    report = "a\u2028b\u2029c\x85d"
    log = tmp_path / "agent.log"
    log.write_text(json.dumps({"type": "result", "result": report}, ensure_ascii=False) + "\n", encoding="utf-8")
    assert so.ClaudeRunner.result(str(log)) == report


def test_a_claude_runner_gives_its_agents_the_run_in_their_environment(tmp_path):
    seen = tmp_path / "seen"
    agent = f"{sys.executable} -c 'import os, sys; open(sys.argv[1], \"w\").write(os.environ[\"SDD_RUN\"])' {seen}"
    runner = so.ClaudeRunner(agent, run="all-4")
    pid = runner.start("Follow role-worker.md.", str(tmp_path), str(tmp_path / "log"), session="s")
    assert runner.procs[pid].wait(timeout=30) == 0
    assert seen.read_text() == f"{so.socket.gethostname()}:all-4"


FAKE_AGENT = """\
import os, signal, subprocess, sys
ready, kind = sys.argv[1:3]
if kind == "wrapped":
    sys.exit(subprocess.call([sys.executable, __file__, ready, "command"]))
child = subprocess.Popen(["sleep", "0" if kind == "ended" else "60"], start_new_session=kind != "helper")
if kind == "ended":
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
with open(ready, "w") as f:
    f.write(str(child.pid))
signal.pause()
"""


@pytest.mark.parametrize("kind, busy", [("command", True), ("wrapped", True), ("helper", False), ("ended", False)])
def test_an_agent_is_busy_while_a_command_in_a_process_group_of_its_own_runs_not_for_its_helpers(tmp_path, kind, busy):
    (tmp_path / "agent.py").write_text(FAKE_AGENT)
    ready = tmp_path / "ready"
    os.mkfifo(ready)
    fd = os.open(ready, os.O_RDWR)
    runner = so.ClaudeRunner(f"{sys.executable} {tmp_path / 'agent.py'} {ready} {kind}")
    pid = runner.start("prompt", str(tmp_path), str(tmp_path / "log"), session="s")
    child = None
    try:
        assert select.select([fd], [], [], 30)[0], (tmp_path / "log").read_text()
        child = int(os.read(fd, 100))
        assert runner.busy(pid) == busy
    finally:
        os.close(fd)
        runner.stop(pid)
        if child and busy:
            os.kill(child, signal.SIGTERM)
        runner.procs[pid].wait(timeout=30)


def test_a_claude_runner_takes_an_agent_with_no_pid_as_ended_and_signals_nothing():
    runner = so.ClaudeRunner()
    assert runner.alive(None) is False
    runner.stop(None)


def test_without_ps_an_agent_counts_as_running_no_command(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert so.ClaudeRunner().busy(os.getpid()) is False


def test_the_orchestrate_entrypoint_runs_the_library_beside_it_whatever_pythonpath_says(tmp_path):
    def entrypoint(script, *args, env=None):
        return subprocess.run([sys.executable, str(script), *args], cwd=tmp_path, env={**os.environ, **(env or {})}, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)

    r = entrypoint(FEATURE / "bin/sdd-orchestrate", "start", "--help")
    assert r.returncode == 0 and r.stdout.startswith("usage: sdd orchestrate start")
    rendered = tmp_path / ".rendered"
    shutil.copytree(FEATURE / "bin", rendered / "bin")
    (rendered / "lib/sdd").mkdir(parents=True)
    (rendered / "lib/sdd/__init__.py").write_text("")
    (rendered / "lib/sdd/orchestrate_cli.py").write_text("def main():\n    print('installed')\n")
    link = tmp_path / "sdd-orchestrate"
    link.symlink_to(rendered / "bin/sdd-orchestrate")
    for script in (rendered / "bin/sdd-orchestrate", link):
        assert entrypoint(script, "status", env={"PYTHONPATH": str(FEATURE / "lib")}).stdout == "installed\n"
