#!/usr/bin/env python3
"""Manages a project's architecture decisions, business rules, tasks and task dependencies.

See ai-workflow/features/sdd/docs/ for the workflow. A project opts in in one of two modes:
  shared  a `sdd: <path>` line in the repo's AGENTS.md (or CLAUDE.md); <path> is
          relative to the repo root and may point into a separate repo. Claims and releases
          are PRs against that repo's main branch.
  local   `git config --local sdd.root <path>`, for repos you don't own: the data
          lives only on this machine and claims are plain file moves.
The local config wins when both are present. `--dir <path>` overrides both, for data that lives
anywhere else: shared mode if <path> is inside a git repo, local mode otherwise.

Layout under the data root:
  arch/YYYY-MM-DD-<slug>.md              architecture decision records (once accepted, edited only with the user's agreement)
  rules/YYYY-MM-DD-<slug>.md             business rules, the same kind of record for product rules
  specs/<slug>.md                        living descriptions of how things are, updated by PRs
  tasks/{todo,in-progress,tech-debt,bug}/<slug>.md
  tasks/done/YYYY-MM-DD/<slug>.md        grouped by the date `sdd done` ran
  questions/{open,answered}/<slug>.md    open questions, linked to tasks and ADRs
  ideas/{open,closed}/<slug>.md          ideas waiting for a planning session, by area

A task's state is the directory its file is in, and its prerequisites are the `after:` list in
its frontmatter, so each task is one self-contained file: branches that add or finish different
tasks never touch the same file and merge cleanly. The dependency graph is derived from those
files (`sdd render`); done tasks keep their `after:` as history. Questions work the same way:
one file each, linked through `tasks:`/`arch:`/`rules:` frontmatter, and an open question that `blocks:`
a task keeps it out of `sdd ready` like an unmet prerequisite. Ideas are never startable: they are
input for a later planning session, ready to plan once the tasks in their `after:` are done.
"""
import argparse
import contextlib
import dataclasses
import functools
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
from collections import namedtuple
from typing import Any, Callable

from . import ops
from .errors import EXIT_UNREACHABLE, Error, Unreachable
from .ops.common import HERE, latest_main, on_main
from .ops.hosting import HOST_VERBS, verb_usage
from .ops.planning import LINKS, SET_KINDS
from .ops.queries import format_escalations
from .ops.review import ROUND_KEYS
from .ops.settings import MERGE_METHODS, MODEL_SLOTS, PUSH_DROPPED, host_config
from .ports import HOSTS, GitVcs
from .project import ADR, ADR_FULL_ONLY, AGENT_FILES, BRIEF_MAX, OPEN_STATES, PROJECT_DOCS, RULE, Project, RevProject


class Context:
    """What a command runs against: the directory it runs in, as a `Vcs`, and the host, when the caller gives one."""

    def __init__(self, vcs, host=None, in_process=False):
        self.vcs = vcs
        self.given_host = host
        self.in_process = in_process  # the caller's process goes on after the command

    def code_repo(self):
        """The repo the command runs in, which may not be the data's, as a `Vcs` at its top level."""
        return self.vcs.for_path(self.vcs.toplevel())

    def host(self, path):
        """The hosting service the repo's `sdd-host:` line names (hosting.md), for the PRs of the checkout at `path`."""
        if self.given_host is not None:
            return self.given_host
        name, method, auto = host_config(self.vcs)
        return HOSTS[name](path, method, auto)


def orchestrate(vcs, data_dir, in_process, rest):
    """`sdd-orchestrate`, next to this package, run with `rest`: in place of this process, unless the caller's goes on
    after the command. Only the command line has it: the orchestrator's own library is what callers import."""
    if data_dir:
        raise Error("orchestrate runs on the repo's own data: drop --dir")
    command = [sys.executable, os.path.normpath(os.path.join(HERE, "..", "..", "bin", "sdd-orchestrate")), *rest]
    if not in_process:
        os.execv(sys.executable, command)
    return subprocess.run(command, cwd=vcs.path, stdin=subprocess.DEVNULL, capture_output=True, text=True)


# --- the declarative commands --------------------------------------------------------------
# Each is a pure function in `sdd.ops` and how its arguments, output and exit code map to the command line
# (adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin).


@dataclasses.dataclass(frozen=True)
class ArgSpec:
    """One argument of a command, and the parameter of its function that takes it. Defaults are immutable (None, a
    tuple): the parser is built once per process, so a list default would be shared by every parse."""
    flags: tuple[str, ...]
    param: str
    help: str = ""
    default: Any = None
    action: str | None = None
    nargs: int | str | None = None
    const: Any = None
    dest: str | None = None  # where argparse puts an option's value, when not under `param`
    metavar: str | None = None
    type: Callable[[str], Any] | None = None
    required: bool = False
    choices: tuple[str, ...] | None = None
    mutex_group: str | None = None

    @property
    def positional(self):
        return not self.flags[0].startswith("-")

    @property
    def attr(self):
        return self.flags[0] if self.positional else self.dest or self.param

    def add_to(self, parser):
        given = {"help": self.help or None, "default": self.default, "action": self.action, "nargs": self.nargs, "const": self.const,
                 "metavar": self.metavar, "type": self.type, "choices": self.choices, "required": self.required or None,
                 "dest": None if self.positional else self.attr}
        parser.add_argument(*self.flags, **{k: v for k, v in given.items() if v is not None})

    def value(self, ns):
        """The value a parse gave it; a list argument as a fresh list, so the function may keep or change it. An option that
        takes any number of values stays None when not given: given with none, it means an empty list."""
        value = getattr(ns, self.attr)
        if value is None and self.nargs == "*" and not self.positional:
            return None
        if self.action in ("append", "extend") or self.nargs in ("+", "*"):
            return list(self.default or ()) if value is None else list(value)
        return value


@dataclasses.dataclass(frozen=True)
class CommandSpec:
    name: str
    fn: Callable[..., Any]
    args: tuple[ArgSpec, ...] = ()
    format_text: Callable[[Any, Any, Any], None] | None = None  # (result, out, err)
    help: str = ""
    json_help: str | None = None  # non-None adds --json, which prints the result (its `json()`, if it has one)
    fixed_kwargs: tuple[tuple[str, Any], ...] = ()
    allows_main: bool | Callable[[argparse.Namespace], bool] = False
    passthrough: bool = False  # everything after the name is its argument, options and `-h` included
    exit_code: Callable[[Any], int] | None = None  # for a result that fails the command without an error
    main_files: Callable[[Project], Any] | None = None  # with --main, the data as main has it, read without a worktree
    main_flag: bool = False  # also takes --main after the command's name
    env_kwargs: tuple[tuple[str, str], ...] = ()  # (param, environment variable): what the command line reads from the environment


# What a command's function gets from where it runs rather than from its arguments: the data root (`--dir`, else the repo's
# configuration) as a `Project` or read once as a `Snapshot`, the directory it runs in as a `Vcs`, the repo there, the
# repo's host, the host of the data's repo (which may not be the code's), `--dir` itself, and whether the caller's process
# goes on after the command.
CONTEXT_PARAMS = ("proj", "snapshot", "vcs", "code_repo", "host", "data_host", "data_dir", "in_process")
MAIN_ONLY = "--main is for read-only commands (ready, show, brief, list, context, checks, questions, blockers, validate, ...)"


class Lazy:
    """What `make()` returns, made when first used: a command reaches the data, the repo or the host only on the paths
    that need them, and fails there as it would have."""

    def __init__(self, make):
        self._make, self._made = make, None

    def __getattr__(self, name):
        if self._made is None:
            self._made = self._make()
        return getattr(self._made, name)


def context_values(names, ctx, data_dir, snapshot=None):
    proj = Lazy(lambda: Project.open(ctx.vcs, data_dir))
    make = {
        "proj": lambda: proj,
        "snapshot": lambda: proj.snapshot() if snapshot is None else snapshot,
        "vcs": lambda: ctx.vcs,
        "code_repo": lambda: Lazy(ctx.code_repo),
        "host": lambda: Lazy(lambda: ctx.host(ctx.code_repo().path)),
        "data_host": lambda: Lazy(lambda: ctx.host(proj.repo.path)),
        "data_dir": lambda: data_dir,
        "in_process": lambda: ctx.in_process,
    }
    return {name: make[name]() for name in names}


def call(spec, kwargs, ctx, data_dir, snapshot=None):
    names = [n for n in inspect.signature(spec.fn).parameters if n in CONTEXT_PARAMS and n not in kwargs]
    return spec.fn(**context_values(names, ctx, data_dir, snapshot), **kwargs)


def run_spec(spec, ns, ctx, out, err):
    main = getattr(ns, "main", False)
    if main and not (spec.allows_main(ns) if callable(spec.allows_main) else spec.allows_main):
        raise Error(MAIN_ONLY)
    kwargs = {**dict(spec.fixed_kwargs), **{param: os.environ.get(var) for param, var in spec.env_kwargs}, **{a.param: a.value(ns) for a in spec.args}}
    if not main:
        result = call(spec, kwargs, ctx, ns.dir)
    else:
        # `--main` reads the data as the remote main branch has it, from a throwaway worktree of it, so a session can see
        # what everyone merged without syncing its own checkout first.
        proj = Project.open(ctx.vcs, ns.dir)
        if proj.mode == "local":
            raise Error("local mode: the data isn't shared, there is no main to read")
        if spec.main_files:
            result = call(spec, kwargs, ctx, ns.dir, spec.main_files(proj).snapshot())
        else:
            result = on_main(proj, lambda p: call(spec, kwargs, ctx, p.root))
    for warning in getattr(result, "warnings", ()):
        err.write(f"{warning}\n")
    if getattr(ns, "json", False):
        out.write(json.dumps(result.json() if hasattr(result, "json") else result) + "\n")
    else:
        spec.format_text(result, out, err)
    return spec.exit_code(result) if spec.exit_code else 0


def write_lines(out, lines):
    out.write("".join(f"{line}\n" for line in lines))


def outcome_text(o, out, err):
    write_lines(out, o.notes)


def config_text(c, out, err):
    write_lines(out, [f"host: {c['host']}", f"merge: {c['merge_method']}{' auto' if c['auto_merge'] else ''}",
                      *(f"model {slot}: {model}" for slot, model in c["models"].items()),
                      *([f"review areas: {' '.join(c['review_areas'])}"] if c["review_areas"] else []),
                      *([f"push dropped: {c['push_dropped']}"] if c["push_dropped"] else [])])


def stale_text(s, out, err):
    if s.local:
        write_lines(out, ["local mode: nothing to sync"])
        return
    write_lines(out, [*s.notes, "\n".join(s.problems) if s.problems else f"up to date with {s.base}"])


def records_text(r, out, err):
    marked = lambda names: ",".join(n + (" (proposed)" if proposed else "") for n, proposed in names)
    if r.amended:
        write_lines(out, ("\t".join([x["name"], str(x["amendments"]), str(x["linked"]), marked(x["own"]), marked(x["shared"])]) for x in r.rows))
    else:
        write_lines(out, ("\t".join([x["name"], x["status"], str(x["refs"]), ",".join(x["areas"]), x["title"]]) for x in r.rows))


def context_text(c, out, err):
    def line(r):
        note = "".join(f" ({k} {', '.join(r[k])})" for k in ("superseded-by", "amended-by") if k in r)
        return f"  {r['name']}\t{r['status']}\t{r['refs']} refs\t{r['title']}{note}{' (cited in the code)' if r['cited'] else ''}"

    lines = [] if c["filtered"] else ["no --area, --grep or --path given: showing only the foundations and business rules (`sdd areas` lists the areas in use)"]
    lines += [f"foundations (ADRs referenced by at least {c['threshold']} tasks or specs):", *map(line, c["foundations"]),
              "matching ADRs:", *map(line, c["adrs"]), "matching business rules:", *map(line, c["rules"]),
              "other business rules (a feature in any area may have to respect them):", *map(line, c["other_rules"])]
    by_area = c["other_rules_by_area"]
    if by_area:
        lines.append(f"  {by_area['count']} more, by area (`sdd rules --area <area>`): " + ", ".join(f"{a} {n}" for a, n in by_area["areas"].items()))
    lines += ["matching specs:", *(f"  {s['name']}\t{s['title']}" for s in c["specs"])]
    if c["unknown"]:
        lines.append("cited in the code but unknown (renamed or never written?): " + ", ".join(c["unknown"]))
    for heading, key in (("tasks referencing the matching ADRs, business rules or specs:", "tasks"),
                         ("questions on them (answered ones may carry requirements):", "questions"),
                         ("ideas in these areas or on them (closed ones were planned or dropped already):", "ideas")):
        lines += [heading, *(f"  {x['slug']}\t{x['state']}\t{x['title']}" for x in c[key])]
    write_lines(out, lines)


def list_text(rows, out, err):
    write_lines(out, ("\t".join([t["slug"], t["state"] if not t["date"] else f"done/{t['date']}", t["title"], t["claimed"]]) for t in rows))


def ready_text(r, out, err):
    toward = "target" in r.data
    write_lines(out, ("\t".join([t["slug"], t["state"], t["title"], str(t["behind"]), ",".join(t["needs"]), t["worker"], t["user_review"]]
                                + ([str(t["chain"])] if toward else [])) for t in r.data["ready"]))


def brief_text(b, out, err):
    """The brief after a table of contents with each part's size, or only the table and the file it went to when too long
    for a tool to print in full."""
    toc = "contents (bytes):\n" + "".join(f"  {size:>6}  {title}\n" for title, _, size, _ in b.parts)
    text = toc + "".join(f"\n=== {title}\n\n{body}\n" for title, body, _, _ in b.parts)
    if len(text) <= BRIEF_MAX:
        out.write(text)
        return
    fd, path = tempfile.mkstemp(prefix=f"sdd-brief-{b.slug}-", suffix=".md")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    out.write(f"{toc}\nThe brief is {len(text.encode())} bytes, too long to print in full: read it from {path}\n")


def round_text(step, out, err):
    write_lines(out, [f"pr: {step['pr']}", *(f"{k}: {','.join(step[k]) if k == 'areas' else step[k]}".rstrip() for k in ROUND_KEYS if k in step)])


def escalations_text(e, out, err):
    write_lines(out, format_escalations(e))


def cost_text(c, out, err):
    if not c["tasks"]:
        write_lines(out, ["0 live tasks"])
        return
    write_lines(out, [f"{c['tasks']} live tasks, brief bytes: median {c['median']}, 90th percentile {c['p90']}, "
                      f"largest {c['largest']['bytes']} ({c['largest']['slug']})",
                      *("\t".join(str(d[k]) for k in ("product", "bytes", "tasks", "kind", "name")) for d in c["docs"])])


def doc_text(d, out, err):
    if d.action == "new":
        write_lines(out, [d.path])
    elif d.action == "list":
        write_lines(out, ("\t".join([x["name"], x["status"], x["path"]]) for x in d.docs))
    else:
        write_lines(out, [line for x in d.docs for line in ([f"{x['path']}: {i}" for i in x["issues"]] if x["status"] == "draft" else [f"{x['name']}: {x['status']}"])])


def questions_text(q, out, err):
    state = lambda r: f"deferred until {','.join(q.revisit[r['slug']])}" if r["deferred"] else r["state"]
    write_lines(out, ("\t".join([r["slug"], state(r), r["title"], ",".join(r["tasks"]), ",".join(r["blocks"]), r["asked"]]) for r in q.rows))


def blockers_text(b, out, err):
    if not b["blockers"]:
        write_lines(out, [f"no question alone blocks a task ({b['open']} open)"])
        return
    write_lines(out, [f"open: {b['open']}", *("\t".join([r["slug"], r["title"], ",".join(s + (" (in-progress)" if s in r["held"] else "") for s in r["blocks"]),
                                                         str(r["downstream"]), r["asked"]]) for r in b["blockers"])])


def validate_text(v, out, err):
    c = v.counts
    write_lines(out, [*(f"warning: {w}" for w in v.advisories), *(f"error: {e}" for e in v.errors),
                      *([] if v.errors else [f"ok: {c['tasks']} tasks, {c['dependencies']} dependencies, {c['adrs']} architecture decisions, "
                                             f"{c['rules']} business rules, {c['open_questions']} open questions, {c['open_ideas']} open ideas"])])


RENDER_STYLES = {
    "todo": "",
    "tech-debt": ' style=dashed',
    "bug": ' color="#c0392b"',
    "in-progress": ' style=filled fillcolor="#ffe08a"',
    "done": ' style=filled fillcolor="#d9d9d9" fontcolor="#666666"',
}


def render_text(g, out, err):
    write_lines(out, ["digraph tasks {\n  rankdir=LR;\n  node [shape=box];",
                      *(f'  "{n["slug"]}" [label="{n["slug"]}\\n({n["state"]})"{RENDER_STYLES.get(n["state"], " color=red")}];' for n in g["nodes"]),
                      *(f'  "{a}" -> "{b}";' for a, b in g["edges"]), "}"])


def host_text(h, out, err):
    if h.verb == "pr-find":
        lines = h.value
    elif h.verb == "comment-list":
        lines = [json.dumps(h.value)]
    elif h.verb == "comment-get":
        lines = [h.value["body"]]
    else:
        lines = [] if h.value is None else [h.value]
    write_lines(out, lines)


def orchestrate_text(r, out, err):
    out.write(r.stdout)
    err.write(r.stderr)


def no_pr_arg(what):
    return ArgSpec(("--no-pr",), "no_pr", action="store_true", help=f"only push the {what}, don't open its PR")


# rule: 2026-12-09-user-review-only-where-needed
USER_REVIEW_HELP = ("what the user checks in its PR, which then waits for their review and blocks unattended merges, whatever its risk; "
                    "only for work the user asked to review or that agents can't verify (no access to the system, nothing to run), not for risk alone")


def record_command(kind, what, create_help):
    return CommandSpec(kind.name, ops.create_record, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--title",), "title", required=True),
        ArgSpec(("--areas",), "areas", nargs="+", action="extend", metavar="AREA", help="areas it belongs to, generic to specific with slashes (e.g. backend/auth)"),
        ArgSpec(("--supersedes",), "supersedes", nargs="+", action="extend", metavar=kind.name.upper(),
                help=f"{what} it replaces entirely; they get `superseded-by` and status superseded"),
        ArgSpec(("--amends",), "amends", nargs="+", action="extend", metavar=kind.name.upper(),
                help=f"{what} it changes in part; they get `amended-by` and otherwise stand. Discouraged: restate the old one in place instead"),
    ), outcome_text, help=create_help, fixed_kwargs=(("kind", kind),))


COMMANDS = (
    CommandSpec("init", ops.init, (
        ArgSpec(("path",), "path", nargs="?", help="data root: relative to the repo root, or any path with --local (default: the current one, else docs)"),
        ArgSpec(("--local",), "local", action="store_true", help="keep the data outside the repo, configured only in this clone's git config"),
        ArgSpec(("--agent-file",), "agent_file", choices=AGENT_FILES,
                help="which agent file gets the instructions section (default: the one that has it, else the first that exists, else AGENTS.md)"),
        ArgSpec(("--host",), "host_name", choices=tuple(HOSTS), help="the repo's hosting service (hosting.md; default github); kept when not given"),
        ArgSpec(("--merge-method",), "merge_method", choices=MERGE_METHODS, help="how PRs merge (default squash); kept when not given"),
        ArgSpec(("--auto-merge",), "auto_merge", choices=("yes", "no"), help="yes: ask the host to merge once the PR's required checks pass, through the merge queue "
                                                                             "if the branch has one; kept when not given"),
        *(ArgSpec((f"--model-{slot}",), f"model_{slot}", metavar="MODEL",
                  help=f"the model orchestrated runs use for {what} (orchestrating.md, \"Models\"); `none` drops it; kept when not given")
          for slot, what in (("default", "workers, reviewers and the rest"), ("light", "workers of tasks marked light"), ("stronger", "workers and reviewers from round 4 on"))),
        ArgSpec(("--review-area",), "review_area", nargs="+", action="extend", metavar="AREA",
                help="the areas whose PRs orchestrated runs approve and leave to the user, each with what's under it "
                     "(orchestrating.md, \"Merge\"); replaces the ones set; `none` drops them; kept when not given"),
        ArgSpec(("--push-dropped",), "push_dropped", choices=PUSH_DROPPED,
                help="what orchestrated runs push of a dropped task's work (orchestrating.md, \"Dropped tasks\"): "
                     "its commits (the default), all of it with the WIP commit of its uncommitted changes, or nothing; kept when not given"),
    ), outcome_text, help="set up the task workflow for this repo (with --dir: only create the layout there)"),
    CommandSpec("config", ops.config, format_text=config_text,
                help="the settings the repo's agent-file section records: host, merge method, auto-merge, models, review areas "
                     "and what runs push of a dropped task's work",
                json_help="print {host, merge_method, auto_merge, models, review_areas, push_dropped}"),
    CommandSpec("root", ops.root, format_text=lambda r, out, err: write_lines(out, [r["root"], f"mode: {r['mode']}"]),
                help="print the data root and mode; fails if the project isn't initialized"),
    CommandSpec("stale", ops.stale, (
        ArgSpec(("--fix",), "fix", action="store_true", help="first drop uncommitted changes that already match main and fast-forward; changes that differ are kept"),
    ), stale_text, help="fetch and fail if the data root is behind main or has uncommitted changes (run before planning)",
        exit_code=lambda s: 1 if s.problems else 0),
    CommandSpec("changes", ops.changes, (
        ArgSpec(("range",), "rev_range", help="A..B, or A for A..HEAD: e.g. <commit the checks ran on>..HEAD, or $(git merge-base origin/main HEAD)..origin/main"),
        ArgSpec(("--docs",), "docs", nargs="+", action="extend", metavar="PATHSPEC",
                help="paths outside the task data that no check reads,as git pathspecs from the repo root (README.md '*/README.md'); "
                     "never Markdown that code reads, such as a prompt or a template"),
    ), lambda c, out, err: write_lines(out, ["\n  ".join([c["kind"], *c["items"]])]),
        help="what a range of commits changed, to tell which checks to run again: code (with the files), tasks (only the task data and --docs paths,"
             "but tasks left todo, tech-debt, bug or in-progress: finished, deleted or renamed) or docs"),
    CommandSpec("new", ops.new, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--title",), "title", required=True),
        ArgSpec(("--tech-debt",), "tech_debt", action="store_true", mutex_group="kind"),
        ArgSpec(("--bug",), "bug", action="store_true", mutex_group="kind", help="something that works wrong today, as against planned work or a shortcut"),
        ArgSpec(("--areas",), "areas", nargs="+", action="extend", metavar="AREA", help="the narrowest areas its change falls in, as for ADRs (`sdd areas`)"),
        ArgSpec(("--after",), "after", nargs="+", action="extend", metavar="PREREQ", help="tasks that must be done first"),
        ArgSpec(("--arch",), "arch", nargs="+", action="extend", metavar="ADR", help="architecture decisions (file name without .md)"),
        ArgSpec(("--rule",), "rule", nargs="+", action="extend", metavar="RULE", help="business rules it must respect (file name without .md)"),
        ArgSpec(("--spec",), "spec", nargs="+", action="extend", metavar="SPEC", help="specs it implements or changes"),
        ArgSpec(("--uses",), "uses", nargs="+", action="extend", metavar="SPEC",
                help="specs of components it relies on without changing them: `sdd brief` prints only their summary"),
        ArgSpec(("--needs",), "needs", nargs="+", action="extend", metavar="WHAT",
                help="what an agent can't provide on its own (e.g. user, secret); `sdd ready` shows it and orchestrated runs skip the task"),
        ArgSpec(("--light",), "light", action="store_true",
                help="a very simple task: sets `worker: light`, so its worker runs on a cheaper model (`sdd ready` shows it)"),
        ArgSpec(("--user-review",), "user_review", metavar="TEXT", help=USER_REVIEW_HELP),
    ), outcome_text, help="create a task in todo (or tech-debt, or bug)"),
    record_command(ADR, "decisions", "create an architecture decision record dated today"),
    record_command(RULE, "rules", "create a business rule dated today: a product rule later features must respect"),
    CommandSpec("accept", ops.accept, (ArgSpec(("names",), "names", nargs="+", metavar="NAME", help="file names without .md"),), outcome_text,
                help="mark proposed architecture decisions or business rules accepted (the plan is agreed)"),
    CommandSpec("retire", ops.retire, (
        ArgSpec(("names",), "names", nargs="+", metavar="NAME", help="file names without .md"),
        ArgSpec(("--into",), "into", nargs="+", action="extend", metavar="SPEC", mutex_group="how", help="the specs that now describe the detail"),
        ArgSpec(("--delete",), "delete", action="store_true", mutex_group="how",
                help="delete the files, in any status, and unlink them from live tasks, specs, open questions and ideas "
                     "and from other records; done tasks, answered questions and closed ideas keep the names as history. Links to "
                     "the files from markdown under the data root become their text"),
    ), outcome_text, help="retire architecture decisions or business rules that recorded a detail, not a decision: they leave force and point at the specs that describe it; "
                          "--delete removes an outdated one that adds nothing, and the links to it from the data root's files"),
    CommandSpec("adrs", ops.records, (
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="only ADRs in these areas (prefix match)"),
        ArgSpec(("--amended",), "amended", action="store_true",
                help="the accepted ADRs to restate in place, most amended first: name, amendments, live tasks linking them, "
                     "its own amendments (the restated ADR supersedes them), the shared ones (they also amend other ADRs and stay in force)"),
    ), records_text, help="list architecture decisions by how many tasks and specs reference them: name, status, refs, areas, title",
        fixed_kwargs=(("kind", ADR), ("include_all", True)), allows_main=True),
    CommandSpec("rules", ops.records, (
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="only rules in these areas (prefix match)"),
        ArgSpec(("--all",), "include_all", action="store_true", help="include superseded, retired and deprecated rules"),
    ), records_text, help="list the business rules in force (proposed or accepted) by how many tasks and specs reference them: name, status, refs, areas, title",
        fixed_kwargs=(("kind", RULE),), allows_main=True),
    CommandSpec("spec", ops.spec, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--title",), "title", required=True),
        ArgSpec(("--areas",), "areas", nargs="+", action="extend", metavar="AREA"),
        ArgSpec(("--arch",), "arch", nargs="+", action="extend", metavar="ADR", help="the decisions behind it"),
        ArgSpec(("--rule",), "rule", nargs="+", action="extend", metavar="RULE", help="the business rules it introduces or respects"),
        ArgSpec(("--feature",), "feature", action="store_true", help="a planned feature's description: Goal, How it works and Shape sections"),
    ), outcome_text, help="create a living spec in specs/: how something is, kept current by the PRs that change it"),
    CommandSpec("areas", ops.areas, format_text=lambda a, out, err: write_lines(out, (f"{n}\t{area}" for area, n in a.items())),
                help="list the areas in use by ADRs, business rules, specs and tasks in any state, with counts", allows_main=True),
    CommandSpec("context", ops.context, (
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="areas the feature touches (prefix match)"),
        ArgSpec(("--grep",), "grep", nargs="+", action="extend", metavar="WORD", help="words to look for in ADR, business rule and spec files"),
        ArgSpec(("--path",), "path", nargs="+", action="extend", metavar="PATH",
                help="code files or directories the feature touches: the ADRs and business rules their `adr:`/`rule:` comments cite"),
    ), context_text, help="reading list for planning: foundation ADRs, ADRs, business rules and specs matching areas, keywords or cited in code, the other business rules, and the tasks, questions and ideas on them",
        allows_main=True),
    CommandSpec("checks", ops.checks, (
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="areas the change touches (prefix match); with --task, added to the task's checks"),
        ArgSpec(("--task",), "task", metavar="SLUG", help="a task: the checks of the ADRs, business rules and specs its brief reads (`arch:`, `rules:` and `spec:`, "
                                                          "with the amendments and successors read with them), not of everything in their areas"),
    ), lambda c, out, err: out.write(ops.format_checks(c)),
        help="review checks from the `## Review checks` of ADRs, business rules and specs: all, or those in some areas or of a task", allows_main=True),
    CommandSpec("link", ops.link, (
        ArgSpec(("slug",), "slug", help="a task, question, idea, spec, architecture decision or business rule"),
        ArgSpec(("--as",), "as_", choices=tuple(LINKS), help="what the slug names, when several kinds share it"),
        ArgSpec(("--arch",), "arch", nargs="+", action="extend", metavar="ADR"),
        ArgSpec(("--rule",), "rule", nargs="+", action="extend", metavar="RULE"),
        ArgSpec(("--spec",), "spec", nargs="+", action="extend", metavar="SPEC"),
        ArgSpec(("--uses",), "uses", nargs="+", action="extend", metavar="SPEC"),
        ArgSpec(("--task",), "task", nargs="+", action="extend", metavar="TASK"),
        ArgSpec(("--blocks",), "blocks", nargs="+", action="extend", metavar="TASK"),
        ArgSpec(("--areas",), "areas", nargs="+", action="extend", metavar="AREA"),
        ArgSpec(("--amends",), "amends", nargs="+", action="extend", metavar="ADR"),
        ArgSpec(("--supersedes",), "supersedes", nargs="+", action="extend", metavar="ADR"),
    ), outcome_text, help="add links to a task (--arch, --rule, --spec, --uses), a question (--task, --blocks, --arch, --rule), an idea (--task, --arch, --rule, --areas), a spec (--arch, --rule), "
                          "or an ADR or business rule (--amends, --supersedes) in any state, instead of editing frontmatter by hand"),
    CommandSpec("unlink", ops.unlink, (
        ArgSpec(("slug",), "slug", metavar="RECORD"),
        ArgSpec(("--amends",), "amends", nargs="+", action="extend", required=True, metavar="OLD", help="the records it no longer amends"),
    ), outcome_text, help="remove amends relations from an ADR or business rule that turned out to be a separate decision, on both sides"),
    CommandSpec("set", ops.set_fields, (
        ArgSpec(("name",), "name", help="an architecture decision, business rule, spec or task"),
        ArgSpec(("--as",), "as_", choices=tuple(SET_KINDS), help="what the name is, when several kinds share it"),
        ArgSpec(("--title",), "title", help="not for a task"),
        ArgSpec(("--areas",), "areas", nargs="*", action="extend", metavar="AREA", help="the new areas, replacing the current ones; none clears them"),
        ArgSpec(("--user-review",), "user_review", nargs="?", const=ops.CLEAR, metavar="TEXT", help="only for a task: " + USER_REVIEW_HELP + "; no text removes it"),
    ), outcome_text, help="set the title (and the matching `# ` heading) or replace the areas of an ADR, business rule or spec, or replace the areas "
                          "or the user review of a task in any state"),
    CommandSpec("dep", ops.dep, (
        ArgSpec(("action",), "action", choices=("add", "rm")),
        ArgSpec(("task",), "task", help="a task, or an open idea: it is ready to plan once its prerequisites are done"),
        ArgSpec(("prereqs",), "prereqs", nargs="+"),
    ), outcome_text, help="add or remove dependencies: TASK (or an open idea) depends on PREREQs"),
    CommandSpec("rm", ops.rm, (ArgSpec(("slug",), "slug"),), outcome_text, help="delete a todo/tech-debt/bug task that nothing depends on"),
    CommandSpec("list", ops.list_tasks, (
        ArgSpec(("state",), "state", nargs="?", choices=(*OPEN_STATES, "done")),
    ), list_text, help="list tasks: slug, state, title, claim",
        json_help="print [{slug, state, date, title, claimed, after, spec, uses, needs, worker, user_review}]", allows_main=True),
    CommandSpec("ready", ops.ready, (
        ArgSpec(("--for",), "target", metavar="SLUG",
                help="only SLUG and the ones it waits on, longest chain to SLUG first; adds that chain's length as a last column, counts only the work waiting on the way to SLUG, and prints to stderr what else holds it up"),
    ), ready_text, help="list todo/tech-debt/bug tasks whose prerequisites are all done: slug, state, title, tasks waiting behind it, needs, worker (light or empty), "
                        "user review (what the user checks in its PR, or empty)",
        json_help="print {cycle, ready: [{slug, state, title, behind, needs, worker, user_review, chain}]}, with --for also target, done, "
                  "closure (the unfinished tasks it waits on, itself included) and stuck ({slug: [what holds it up]})", allows_main=True),
    CommandSpec("show", ops.show, (ArgSpec(("slug",), "slug"),), lambda s, out, err: out.write(ops.format_show(s)),
                help="show a task's state, file, dependencies, architecture decisions and business rules", allows_main=True),
    CommandSpec("brief", ops.brief, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--review",), "review", action="store_true", mutex_group="for",
                help="what a reviewer reads: also the project docs and the dependents' task files, and when the PR has earlier "
                     "reviews or decisions, their comments and the commit range of the fixes (needs `gh`)"),
        ArgSpec(("--fix",), "fix", action="store_true", mutex_group="for",
                help="what a fix worker reads: also the PR's description and the latest review comment; fails unless that review is of HEAD (needs `gh`)"),
        ArgSpec(("--full",), "full", action="store_true", help="print ADRs whole, not only their Intent and Decision: also " + ", ".join(ADR_FULL_ONLY)
                + "; the specs it uses whole, not only their summary; and answered questions whole, not only their Answer"),
    ), brief_text, help="print a task with its ADRs and rules (each followed by its amendments and successors), specs, questions and review checks, after a table of contents; --review adds goal, principles and dependents; to a file when too long to print",
        allows_main=True),
    CommandSpec("round", ops.review_round, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--pr",), "pr", type=int, metavar="NUMBER", help="the PR, instead of the open one whose head branch is the slug"),
    ), round_text, help="what to do next on a task's PR, from its sdd-review and sdd-decisions comments: pr, round, next (review, fix, final-fix, approve, stop), "
                        "agent, model, escalate, risk, areas, reviews, decisions, range, unreviewed (the final fix's commits that land without a re-review), "
                        "commit (at approve, the commit the last review or decisions cover: the one to merge), "
                        "rules (needs `gh`)",
        json_help="print the same fields as one object; at approve, risk is the last review's and areas the ones all the PR's reviews named, "
                  "left out when the last one has no areas=", allows_main=True),
    CommandSpec("escalate", ops.escalate, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--round",), "round_number", type=int, required=True, metavar="N", help="the review's round"),
    ), outcome_text, help="record that a light task's review found more than lows in a round, so its fix went to the default model: sets `escalated`, uncommitted"),
    CommandSpec("escalations", ops.escalations, format_text=escalations_text,
                help="how many done light tasks were escalated, then those: slug, round, title", allows_main=True),
    CommandSpec("cost", ops.cost, (
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="only docs in these areas (prefix match)"),
        ArgSpec(("--top",), "top", type=int, default=15, metavar="N", help="how many docs to list (default 15)"),
    ), cost_text, help="what the docs cost to read: the live tasks' brief sizes, then each ADR, business rule and spec they load "
                       "by its bytes times the tasks loading it: product, bytes, tasks, kind, name", allows_main=True),
    CommandSpec("doc", ops.doc, (
        ArgSpec(("action",), "action", choices=("new", "list", "check")),
        ArgSpec(("name",), "name", nargs="?", choices=tuple(PROJECT_DOCS)),
        ArgSpec(("--force",), "force", action="store_true", help="with new: overwrite an existing doc"),
    ), doc_text, help="project docs (goal, principles): new writes the template, list shows their status, check fails on drafts",
        allows_main=lambda ns: ns.action != "new", exit_code=lambda d: 1 if d.action == "check" and any(x["status"] == "draft" for x in d.docs) else 0),
    CommandSpec("ask", ops.ask, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--title",), "title", required=True),
        ArgSpec(("--task",), "task", nargs="+", action="extend", metavar="TASK", help="tasks the question came up in or concerns"),
        ArgSpec(("--arch",), "arch", nargs="+", action="extend", metavar="ADR", help="architecture decisions it touches (file name without .md)"),
        ArgSpec(("--rule",), "rule", nargs="+", action="extend", metavar="RULE", help="business rules it touches (file name without .md)"),
        ArgSpec(("--blocks",), "blocks", nargs="+", action="extend", metavar="TASK", help="tasks that can't start until it's answered"),
    ), outcome_text, help="record an open question, linked to the tasks and ADRs it concerns"),
    CommandSpec("questions", ops.questions, (
        ArgSpec(("--task",), "task", metavar="SLUG", help="only questions linked to or blocking this task"),
        ArgSpec(("--arch",), "arch", metavar="ADR", help="only questions touching this architecture decision"),
        ArgSpec(("--rule",), "rule", metavar="RULE", help="only questions touching this business rule"),
        ArgSpec(("--all",), "include_all", action="store_true", help="include answered questions"),
        ArgSpec(("--since",), "since", metavar="REV", help="only questions added since this commit (shared mode)"),
        ArgSpec(("--stale",), "stale", action="store_true", help="only open questions whose linked tasks are all done: to close (answering.md, \"Stale questions\")"),
    ), questions_text, help="list open questions by priority (most blocked tasks, most linked tasks, oldest): slug, state, title, tasks, blocked tasks, asked",
        json_help="print [{slug, state, deferred, title, tasks, blocks, asked}]", allows_main=True),
    CommandSpec("blockers", ops.blockers, format_text=blockers_text,
                help="open questions that are the only thing holding up a task: slug, title, blocked tasks, work waiting behind them, asked",
                json_help="print {open, blockers: [{slug, title, blocks, held, downstream, asked}]}; held are the blocked tasks already in progress",
                allows_main=True, main_flag=True,
                # The sdd-decisions plugin runs `sdd blockers --main` every minute: main's objects are read without a worktree.
                main_files=lambda proj: RevProject(proj, latest_main(proj.repo), dirs=("tasks", "questions"))),
    CommandSpec("defer", ops.defer, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--until",), "until", nargs="+", action="extend", required=True, metavar="TASK"),
    ), outcome_text, help="hide an open question from the default list until the given tasks are done"),
    CommandSpec("answer", ops.answer, (ArgSpec(("slug",), "slug"),), outcome_text, help="mark a question answered once its `## Answer` section is written"),
    CommandSpec("idea", ops.idea, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--title",), "title", required=True),
        ArgSpec(("--areas",), "areas", nargs="+", action="extend", metavar="AREA", help="areas it belongs to, as for ADRs (`sdd areas`)"),
        ArgSpec(("--after",), "after", nargs="+", action="extend", metavar="TASK", help="tasks that must be done before it can be planned"),
        ArgSpec(("--task",), "task", nargs="+", action="extend", metavar="TASK", help="tasks it came up in or concerns"),
        ArgSpec(("--arch",), "arch", nargs="+", action="extend", metavar="ADR", help="architecture decisions it touches (file name without .md)"),
        ArgSpec(("--rule",), "rule", nargs="+", action="extend", metavar="RULE", help="business rules it touches (file name without .md)"),
    ), outcome_text, help="record an idea for a later planning session: never startable, found by `sdd context` in its areas"),
    CommandSpec("ideas", ops.ideas, (
        ArgSpec(("--ready",), "ready", action="store_true", help="only the open ideas whose prerequisites are done"),
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="only ideas in these areas (prefix match)"),
        ArgSpec(("--all",), "include_all", action="store_true", help="include closed ideas"),
    ), lambda rows, out, err: write_lines(out, ("\t".join([i["slug"], i["state"], i["title"], ",".join(i["areas"]), i["raised"]]) for i in rows)),
        help="list open ideas, ready to plan first, then oldest: slug, state (ready, waiting on <tasks>, closed), title, areas, raised", allows_main=True),
    CommandSpec("close-idea", ops.close_idea, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--into",), "into", nargs="+", action="extend", metavar="ITEM", help="the tasks, ADRs, business rules and specs it was planned into"),
    ), outcome_text, help="close an idea once its `## Outcome` says what planning made of it (planned, or dropped and why)"),
    CommandSpec("validate", ops.validate, format_text=validate_text,
                help="check task, question and idea files: frontmatter, dependencies form a DAG, references exist", allows_main=True,
                exit_code=lambda v: 1 if v.errors else 0),
    CommandSpec("render", ops.render, (ArgSpec(("--hide-done",), "hide_done", action="store_true"),), render_text,
                help="print the dependency graph as styled DOT (pipe to `dot -Tsvg`)", allows_main=True),
    CommandSpec("start", ops.start, (
        ArgSpec(("slugs",), "slugs", nargs="+", metavar="slug"),
        no_pr_arg("claim branch"),
        ArgSpec(("--merge",), "merge", action="store_true", help="merge the claim PR and wait until it is on main; fails if the host refuses it or it doesn't land"),
        ArgSpec(("--branch",), "branch", action="store_true", help="then create and switch to branch <slug> from the remote main in this checkout (single task only)"),
    ), outcome_text, help="claim ready tasks: opens one claim PR against main (local mode: moves them directly)",
        # An orchestrated run's agents have SDD_RUN (`<host>:<run>`), which their claims record.
        env_kwargs=(("run_id", "SDD_RUN"),)),
    CommandSpec("ship", ops.ship, (
        ArgSpec(("--title",), "title", required=True, help="the commit and PR title"),
        ArgSpec(("--body",), "body", help="the PR description"),
        ArgSpec(("--branch",), "branch", metavar="NAME", help="branch name (default: ship/<title slug>)"),
        ArgSpec(("--merge",), "merge", action="store_true", help="merge it, wait until it is on main and drop the shipped changes from this checkout"),
        no_pr_arg("branch"),
    ), outcome_text, help="commit the uncommitted changes under the data root on a branch from main and open a PR (planning, answers)"),
    CommandSpec("release", ops.release, (
        ArgSpec(("slug",), "slug"),
        ArgSpec(("--tech-debt",), "tech_debt", action="store_true", mutex_group="kind", help="move it to tech-debt instead of todo"),
        ArgSpec(("--bug",), "bug", action="store_true", mutex_group="kind", help="move it to bug instead of todo"),
        no_pr_arg("release branch"),
    ), outcome_text, help="un-claim an in-progress task: opens a release PR (local mode: moves it directly)"),
    CommandSpec("orchestrate", orchestrate, (ArgSpec(("rest",), "rest", nargs=argparse.REMAINDER),), orchestrate_text,
                help="run ready tasks end to end with headless agents (`sdd-orchestrate`, next to this file; `sdd orchestrate --help` for its commands)",
                passthrough=True, exit_code=lambda r: r.returncode),
    CommandSpec("done", ops.done, (
        ArgSpec(("slug",), "slug"),
        no_pr_arg("done branch"),
        ArgSpec(("--merge",), "merge", action="store_true", help="separate data repo: merge the PR and wait until it is on main"),
    ), outcome_text, help="move an in-progress task to done/<today> (separate data repo: opens a PR there)"),
    CommandSpec("host", ops.host, (
        ArgSpec(("verb",), "verb", choices=tuple(HOST_VERBS)),
        ArgSpec(("args",), "operands", nargs="*"),
    ), host_text, help="one operation on the hosting service the repo's `sdd-host:` line names (hosting.md): "
                       + "; ".join(f"{v} {verb_usage(v)}" for v in HOST_VERBS)),
)
SPECS = {spec.name: spec for spec in COMMANDS}


def add_command(sub, spec):
    # REMAINDER alone refuses a first argument that looks like an option; with a prefix nobody types, none does.
    options = {"add_help": False, "prefix_chars": "\0"} if spec.passthrough else {}
    s = sub.add_parser(spec.name, help=spec.help, **options)
    groups = {}
    for a in spec.args:
        if a.mutex_group and a.mutex_group not in groups:
            groups[a.mutex_group] = s.add_mutually_exclusive_group()
        a.add_to(groups.get(a.mutex_group, s))
    if spec.json_help is not None:
        s.add_argument("--json", action="store_true", help=spec.json_help)
    if spec.main_flag:
        # Suppressed when absent, so `sdd --main blockers` keeps the global flag.
        s.add_argument("--main", action="store_true", dest="main", default=argparse.SUPPRESS, help="same as the global --main, kept for callers that pass it here")
    s.set_defaults(declared=spec)


@functools.lru_cache(maxsize=None)
def build_parser():
    """Built once per process: it takes longer than most commands `invoke()` runs."""
    p = argparse.ArgumentParser(prog="sdd", description=__doc__.split("\n")[0])
    p.add_argument("--dir", metavar="PATH", help="use the data root at PATH instead of the repo's configuration")
    p.add_argument("--main", action="store_true", help="read the data as the remote main branch has it, not this checkout (shared mode, read-only commands)")
    sub = p.add_subparsers(dest="cmd", required=True)
    for spec in COMMANDS:
        add_command(sub, spec)
    return p


def dispatch(argv, ctx):
    """Runs one command and returns its exit code; argparse exits by itself on `--help` and on arguments it refuses."""
    ns = build_parser().parse_args(argv)
    try:
        return run_spec(ns.declared, ns, ctx, sys.stdout, sys.stderr)
    except Error as e:
        # What the command did before it failed (a PR it opened, a claim it merged) is still news to whoever ran it.
        write_lines(sys.stdout, getattr(e, "notes", ()))
        print(f"sdd: {e}", file=sys.stderr)
        return EXIT_UNREACHABLE if isinstance(e, Unreachable) else 1


Result = namedtuple("Result", "returncode stdout stderr")


def invoke(argv, cwd=None, vcs=None, host=None):
    """Runs a command in this process as `sdd <argv>` run in `cwd` would, and returns what it printed and its exit code.
    `vcs` and `host` stand in for git and the repo's hosting service; without `cwd`, `vcs` is where the command runs."""
    out, err = io.StringIO(), io.StringIO()
    if vcs is None or cwd is not None:
        # The real path, which is what a process started in `cwd` gets as its own.
        path = os.path.realpath(os.getcwd() if cwd is None else cwd)
        vcs = vcs.for_path(path) if vcs else GitVcs(path)
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = dispatch([str(a) for a in argv], Context(vcs, host, in_process=True))
        except SystemExit as e:
            code = e.code
            if code is None:
                code = 0
            elif not isinstance(code, int):
                print(code, file=sys.stderr)
                code = 1
    return Result(code, out.getvalue(), err.getvalue())


def main():
    sys.exit(dispatch(sys.argv[1:], Context(GitVcs(os.getcwd()))))
