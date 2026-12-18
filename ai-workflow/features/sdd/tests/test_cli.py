"""`sdd.cli`'s declarative layer: how each `CommandSpec` maps the command line to its `sdd.ops` function and back. What the
commands do is test_sdd.py's."""
import argparse
import ast
import builtins
import inspect
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import sdd  # noqa: E402
import sdd.cli  # noqa: E402
import sdd.ops  # noqa: E402
from sdd.cli import COMMANDS, CONTEXT_PARAMS, ArgSpec, CommandSpec  # noqa: E402


LIB = Path(__file__).resolve().parents[1] / "lib" / "sdd"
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
