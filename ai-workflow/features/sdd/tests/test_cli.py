"""`sdd.cli`'s declarative layer: how each `CommandSpec` maps the command line to its `sdd.ops` function and back. What the
commands do is test_sdd.py's."""
import argparse
import builtins
import inspect
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import sdd  # noqa: E402
import sdd.cli  # noqa: E402
import sdd.ops  # noqa: E402
from sdd.cli import COMMANDS, CONTEXT_PARAMS, ArgSpec, CommandSpec  # noqa: E402


@pytest.mark.parametrize("spec", COMMANDS, ids=lambda s: s.name)
def test_every_command_binds_to_its_ops_function(spec):
    params = inspect.signature(spec.fn).parameters
    given = [a.param for a in spec.args] + [k for k, _ in spec.fixed_kwargs]
    assert spec.fn.__module__.startswith("sdd.ops.")
    assert len(given) == len(set(given)) and set(given) <= set(params) and not set(given) & set(CONTEXT_PARAMS)
    required = {n for n, p in params.items() if p.default is inspect.Parameter.empty}
    assert required <= set(given) | set(CONTEXT_PARAMS)
    assert all(a.default is None or isinstance(a.default, (str, int, tuple)) for a in spec.args)


def test_no_op_or_parameter_shadows_a_builtin():
    names = set(sdd.ops.__all__) | {p for spec in COMMANDS for p in inspect.signature(spec.fn).parameters}
    assert not {n for n in names if hasattr(builtins, n)}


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
