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
import datetime
import functools
import inspect
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections import namedtuple
from typing import Any, Callable

from . import ops
from .errors import EXIT_UNREACHABLE, Error, Unreachable, retry_seconds
from .ops.common import HERE, REMOTE, default_branch, on_main, latest_main, project_in, sync_with_main, text_at, throwaway_worktree
from .ops.review import ROUND_KEYS, pr_number
from .ops.settings import (MERGE_METHODS, MODEL_SLOTS, PUSH_DROPPED, SECTION_FOOTER, SECTION_HEADER, format_section, host_config, hosting_lines,
                           tooling_url)
from .ports import HOSTS, GitVcs, VcsError
from .project import (ADR, ADR_FULL_ONLY, AGENT_FILES, BRIEF_MAX, COMPONENT_SPEC_SECTIONS, FEATURE_SPEC_SECTIONS, FRONTMATTER_RE, IDEA_TEMPLATE,
                      KINDS, LIVE_STATUSES, LOCAL_KEY, OPEN_STATES, PROJECT_DOCS, QUESTION_TEMPLATE, RECORD_RE, RULE, SPEC_TEMPLATE, STARTABLE,
                      TASK_TEMPLATE, Graph, Project, RevProject, check_areas, check_dag, check_slug, drop_links, not_ready, read_marker, resolve,
                      try_toplevel, without_code)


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


def open_project(args):
    return Project.open(args.ctx.vcs, args.dir)


def today():
    return datetime.date.today().isoformat()


def warn_amended(records, old, amended_by):
    live = [x for x in amended_by if x not in records or records[x].meta.get("status") in LIVE_STATUSES]
    print(f"warning: {old} now has {len(live)} amendments: a decision split over several records is read with all of them; "
          f"when this change refines {old}, restate {old} in place instead (planning.md, \"Changing a record\")", file=sys.stderr)


def require_records(proj, args):
    """Fails on an `--arch`/`--rule` name that isn't a record of that kind."""
    for kind in KINDS:
        known = proj.records(kind)
        for name in getattr(args, kind.opt):
            if name not in known:
                raise Error(f"unknown {kind.label}: {name}")


def link_fields(args):
    return {kind.link: ", ".join(getattr(args, kind.opt)) for kind in KINDS}


def claim_stamp(repo):
    # Unique per claim, so two claim PRs for the same task write different content to the same
    # file and the second one conflicts once the first is merged, instead of merging cleanly.
    who = repo.config_get("user.email") if repo else None
    who_part = f" {who}" if who else ""
    # An orchestrated run's agents have SDD_RUN (`<host>:<run>`), so an orphaned claim can be told from a live one.
    run = os.environ.get("SDD_RUN", "").strip()
    run_part = f" run={run}" if run else ""
    return f"{datetime.datetime.now().astimezone().isoformat(timespec='seconds')}{who_part} {os.urandom(3).hex()}{run_part}"


# --- PRs against main ----------------------------------------------------------------------


def open_pr(ctx, proj, branch, title, body, mutate, create_pr=True):
    """Applies `mutate(Project, repo)` on top of the remote main branch and opens a PR with it.

    Runs in a throwaway worktree, so it works with a dirty checkout and never touches the
    caller's branch. `branch` is deterministic per task and pushed without force, so a
    concurrent claim of the same task fails at push time rather than at merge time.
    """
    repo = proj.repo
    base = default_branch(repo)
    repo.fetch(REMOTE, base)
    with throwaway_worktree(repo, f"{REMOTE}/{base}") as worktree:
        mutate(project_in(proj, worktree), repo)
        worktree.commit_all(title, proj.rel)
        try:
            worktree.push(REMOTE, f"HEAD:refs/heads/{branch}")
        except VcsError as e:
            raise Error(f"could not push {branch} (an open PR from that branch may already exist):\n{e.detail}") from None
        return create_pr_for(ctx, base, branch, title, body, worktree.path) if create_pr else f"pushed {branch}"


def create_pr_for(ctx, base, branch, title, body, path):
    try:
        return ctx.host(path).pr_create(base, branch, title, body)
    except Unreachable:
        raise
    except Error as e:
        raise Error(f"pushed {branch} but opening its PR failed: {e}") from None


def land(ctx, url, repo, branch=None, wait=None):
    """Asks the host to merge one of sdd's own PRs (a claim, a plan, an answer) and returns once it is on main,
    however the repo lands PRs: at once, once its checks pass, or through a queue. What comes next builds on it."""
    number, host = pr_number(url), ctx.host(repo.path)
    host.pr_merge(number)
    deadline = time.monotonic() + (MERGE_WAIT_SECONDS if wait is None else wait)
    while True:
        state = host.pr_state(number)
        kind = state.split()[0] if state else ""
        if kind == "merged":
            break
        if kind not in ("open", "waiting"):
            raise Error(f"{url} didn't merge: {state or 'the host gave no state'}")
        if time.monotonic() >= deadline:
            raise Error(f"{url} isn't merged after {round((MERGE_WAIT_SECONDS if wait is None else wait) / 60)} min: {state}")
        time.sleep(MERGE_POLL_SECONDS)
    if branch:
        # Claim branches are deterministic per task: one left behind would refuse the next claim of it.
        repo.delete_remote_branch(REMOTE, branch)


# --- the hosting service -------------------------------------------------------------------


MERGE_WAIT_SECONDS = 30 * 60
MERGE_POLL_SECONDS = 5
# Each verb's arguments; a trailing `?` marks an optional one.
HOST_VERBS = {
    "pr-create": ("base", "head", "title", "body-file"),
    "pr-find": ("branch",),
    "pr-body": ("pr",),
    "pr-state": ("pr",),
    "pr-merge": ("pr", "head?"),
    "pr-cancel-merge": ("pr",),
    "pr-ready": ("pr",),
    "pr-approve": ("pr",),
    "comment-post": ("pr", "file"),
    "comment-list": ("pr",),
    "comment-get": ("pr", "id"),
}


def body_text(ctx, path):
    """The text of a PR or comment body, byte for byte: the host writes it back the same way."""
    try:
        with open(os.path.join(ctx.vcs.path, path), encoding="utf-8", errors="surrogateescape", newline="") as f:
            return f.read()
    except OSError as e:
        raise Error(f"can't read {path}: {e.strerror}") from None


def cmd_host(args):
    verb, given, names = args.verb, args.args, HOST_VERBS[args.verb]
    if not len([n for n in names if not n.endswith("?")]) <= len(given) <= len(names):
        raise Error(f"sdd host {verb} takes {' '.join(f'[{n[:-1]}]' if n.endswith('?') else f'<{n}>' for n in names)}")
    host = args.ctx.host(args.ctx.vcs.path)
    if names[-1] in ("body-file", "file"):
        given = [*given[:-1], body_text(args.ctx, given[-1])]
    result = getattr(host, verb.replace("-", "_"))(*given)
    if verb == "pr-find":
        lines = result
    elif verb == "comment-list":
        lines = [json.dumps(result)]
    elif verb == "comment-get":
        lines = [result["body"]]
    else:
        lines = [] if result is None else [result]
    sys.stdout.write("".join(f"{line}\n" for line in lines))


def slugify(text, limit=40):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")[:limit].rstrip("-") or "changes"


# --- commands that change the data ---------------------------------------------------------


def update_agent_file(repo, name, data_path, args):
    content = repo.read_file(name) if repo.is_file(name) else ""
    new_section = format_section(tooling_url(repo), data_path, hosting_lines(content, args))
    if SECTION_HEADER in content and SECTION_FOOTER in content:
        pattern = re.compile(rf"{re.escape(SECTION_HEADER)}.*?{re.escape(SECTION_FOOTER)}\n?", re.S)
        updated = pattern.sub(new_section, content)
    else:
        sep = "\n\n" if content and not content.endswith("\n\n") else ("\n" if content and not content.endswith("\n") else "")
        updated = content + sep + new_section
    repo.write_file(name, updated)


def cmd_init(args):
    vcs = args.ctx.vcs
    hosting = (args.host or args.merge_method or args.auto_merge or any(getattr(args, f"model_{s}") for s in MODEL_SLOTS) or args.review_area
               or args.push_dropped)
    if args.review_area and args.review_area != ["none"]:
        if "none" in args.review_area:
            raise Error("--review-area takes areas, or `none` alone to drop the line")
        check_areas(args.review_area)
        slashed = [a for a in args.review_area if "" in a.split("/")]
        if slashed:
            raise Error(f"invalid review area {slashed[0]!r}: with a leading, trailing or doubled `/` it would cover nothing")
    if args.dir:
        if args.path or args.local or args.agent_file or hosting:
            raise Error("--dir only creates the layout; to configure a repo use `sdd init [--local] <path>`")
        root = resolve(vcs, args.dir)
    elif args.local:
        if args.agent_file or hosting:
            raise Error("--agent-file, --host, --merge-method, --auto-merge, --model-*, --review-area and --push-dropped only apply to shared mode")
        repo = args.ctx.code_repo()
        current = repo.local_config(LOCAL_KEY)
        args.path = args.path or current
        if not args.path:
            raise Error("--local needs a path for the data, e.g. ~/task-data/<project>")
        root = resolve(vcs, args.path)
        repo.set_local_config(LOCAL_KEY, root)
        action = "updated" if current else "set"
        print(f"{action} `git config --local {LOCAL_KEY} {root}`")
    else:
        repo = args.ctx.code_repo()
        marker, marker_file = read_marker(repo)
        args.path = args.path or marker or "docs"
        root = os.path.normpath(os.path.join(repo.path, args.path))
    proj = Project(vcs, root)
    vcs.make_dir(os.path.join(root, ADR.dir))
    proj.ensure_dirs()
    if not args.local and not args.dir:
        # Keep the section where it already is unless told otherwise; a repo with both files
        # gets it in AGENTS.md, which CLAUDE.md can pull in with an `@AGENTS.md` line.
        name = args.agent_file or marker_file or next((n for n in AGENT_FILES if repo.is_file(n)), AGENT_FILES[0])
        if marker_file and name != marker_file:
            raise Error(f"the `sdd:` line already lives in {marker_file}; remove its section before moving it to {name}")
        update_agent_file(repo, name, args.path, args)
        action = "updated" if marker else "added"
        print(f"{action} task workflow instructions and `sdd: {args.path}` in {os.path.join(repo.path, name)}")
        if name == "AGENTS.md" and not repo.is_file("CLAUDE.md"):
            print("note: Claude Code only loads CLAUDE.md; add one containing `@AGENTS.md` if the repo is used with it")


def user_review_text(text):
    text = text.strip()
    if not text:
        raise Error("--user-review needs a text: what the user checks")
    # Frontmatter is read with splitlines(), which also breaks on \f, \x85, U+2028 and the like.
    if len(text.splitlines()) > 1:
        raise Error("--user-review can't contain a newline")
    return text


def cmd_new(args):
    check_slug(args.slug)
    check_areas(args.areas)
    user_review = None if args.user_review is None else user_review_text(args.user_review)
    proj = open_project(args)
    tasks = proj.tasks()
    if args.slug in tasks:
        raise Error(f"task {args.slug} already exists")
    require_records(proj, args)
    for p in args.after:
        if p not in tasks:
            raise Error(f"unknown prerequisite: {p}")
    specs = proj.specs()
    for s in [*args.spec, *args.uses]:
        if s not in specs:
            raise Error(f"unknown spec: {s}")
    state = "bug" if args.bug else "tech-debt" if args.tech_debt else "todo"
    proj.ensure_dirs()
    path = os.path.join(proj.tasks_dir, state, f"{args.slug}.md")
    proj.write(path, TASK_TEMPLATE.format(title=args.title, areas=", ".join(args.areas), after=", ".join(args.after), **link_fields(args)))
    if args.spec:
        proj.set_meta(path, "spec", args.spec)
    if args.uses:
        proj.set_meta(path, "uses", args.uses)
    if args.needs:
        proj.set_meta(path, "needs", args.needs)
    if args.light:
        proj.set_meta(path, "worker", "light")
    if user_review is not None:
        proj.set_meta(path, "user-review", user_review)
    print(path)


def cmd_record(args):
    """Creates an ADR or a business rule (`args.kind`), and points the records it amends or supersedes at it."""
    kind = args.kind
    check_slug(args.slug)
    check_areas(args.areas)
    proj = open_project(args)
    for name, r in proj.all_records().items():
        m = RECORD_RE.match(name + ".md")
        if m and m.group(2) == args.slug:
            raise Error(f"{r.kind.label} with slug {args.slug} already exists: {name}")
    records = proj.records(kind)
    name = f"{today()}-{args.slug}"
    for key, back in (("supersedes", "superseded-by"), ("amends", "amended-by")):
        for old in getattr(args, key):
            if old not in records:
                raise Error(f"unknown {kind.label}: {old}")
            if records[old].legacy:
                raise Error(f"{records[old].path} has no frontmatter to record `{back}` in")
    path = os.path.join(proj.root, kind.dir, f"{name}.md")
    proj.write(path, kind.template.format(title=args.title, date=today(), areas=", ".join(args.areas),
                                          supersedes=", ".join(args.supersedes), amends=", ".join(args.amends)))
    # The old record's body stays as written; only its frontmatter points forward.
    for key, back in (("supersedes", "superseded-by"), ("amends", "amended-by")):
        for old in getattr(args, key):
            current = records[old].meta.get(back) or []
            updated = current + [name] if name not in current else current
            proj.set_meta(records[old].path, back, updated)
            if key == "supersedes" and records[old].meta.get("status") != "superseded":
                proj.set_meta(records[old].path, "status", "superseded")
            if key == "amends":
                warn_amended(records, old, updated)
    print(path)


def cmd_accept(args):
    """Marks proposed ADRs and business rules accepted once the plan is agreed; from then on `validate` flags changes to
    their body, which the user agrees to."""
    proj = open_project(args)
    records = proj.all_records()
    for name in args.names:
        a = records.get(name)
        if not a:
            raise Error(f"unknown architecture decision or business rule: {name}")
        if a.legacy:
            raise Error(f"{a.path} has no frontmatter to record the status in")
        if a.meta.get("status") != "proposed":
            raise Error(f"{name} is {a.meta.get('status')}, not proposed")
        proj.set_meta(a.path, "status", "accepted")
        print(f"accepted {name}")


def cmd_retire(args):
    """Takes ADRs and business rules that recorded a detail, not a decision, out of force; the record stays as history
    and points at the specs that describe the detail now. With `--delete`, one that adds nothing is removed instead,
    and unlinked from what is still live."""
    proj = open_project(args)
    records, specs = proj.all_records(), proj.specs()
    for x in args.into:
        if x not in specs:
            raise Error(f"unknown spec: {x}")
    for name in args.names:
        a = records.get(name)
        if not a:
            raise Error(f"unknown architecture decision or business rule: {name}")
        if args.delete:
            continue
        if a.legacy:
            raise Error(f"{a.path} has no frontmatter to record the status in")
        if a.meta.get("status") not in LIVE_STATUSES:
            raise Error(f"{name} is {a.meta.get('status')}, not in force")
    if args.delete:
        return delete_records(proj, records, set(args.names))
    for name in args.names:
        proj.set_meta(records[name].path, "status", "retired")
        if args.into:
            proj.set_meta(records[name].path, "into", args.into)
        print(f"retired {name}")


def delete_records(proj, records, names):
    """Deletes the records `names` and their links from live tasks, specs, open questions and ideas and from the other
    records. Done tasks, answered questions and closed ideas keep the names as history."""
    live = [t for t in proj.tasks().values() if t.state != "done"] + list(proj.specs().values())
    live += [x for x in [*proj.questions().values(), *proj.ideas().values()] if x.state == "open"]
    links = [(item, (ADR.link, RULE.link)) for item in live]
    links += [(r, ("supersedes", "amends", "superseded-by", "amended-by")) for n, r in records.items() if n not in names and not r.legacy]
    # A link to a deleted file keeps its text: the sentence around it still reads, and nothing points at a missing file.
    gone = {os.path.abspath(records[n].path): n for n in names}
    files = {os.path.basename(p) for p in gone}
    rewrites = []
    for path in proj.markdown():
        if os.path.abspath(path) in gone:
            continue
        text = proj.read(path)
        if not any(f in text for f in files):
            continue
        top = os.path.dirname(path)
        target_of = lambda t: gone.get(os.path.abspath(os.path.join(top, urllib.parse.unquote(t.partition("#")[0]))))
        new, dropped = drop_links(text, lambda t: target_of(t) is not None)
        if dropped:
            rewrites.append((path, new, {target_of(t) for t in dropped}))
    for path, text, dropped in rewrites:
        proj.write(path, text)
        print(f"rewrote links to {', '.join(sorted(dropped))} in {path}")
    for item, keys in links:
        removed = []
        for key in keys:
            current = item.meta.get(key) or []
            if names & set(current):
                proj.set_meta(item.path, key, [x for x in current if x not in names])
                removed += [x for x in current if x in names and x not in removed]
        if removed:
            print(f"unlinked {', '.join(removed)} from {item.path}")
        if item.meta.get("status") == "superseded" and set(item.meta.get("superseded-by") or []) <= names and item.meta.get("superseded-by"):
            print(f"{item.path}: superseded with no successor left, so it is no longer in force")
    for name in sorted(names):
        proj.remove(records[name].path)
        print(f"deleted {records[name].path}")
    if try_toplevel(proj.vcs):
        files = " ".join(f"-e {os.path.basename(records[n].path)}" for n in sorted(names))
        print(f"note: files outside the data root (a README, code) are not rewritten; `git grep -nF {files}` finds what still links to them")


def add_links(proj, path, meta, key, new):
    if new:
        current = list(meta.get(key) or [])
        proj.set_meta(path, key, current + [x for x in new if x not in current])


LINKS = {
    "task": ("arch", "rule", "spec", "uses"),
    "question": ("task", "blocks", "arch", "rule"),
    "idea": ("task", "arch", "rule", "areas"),
    "spec": ("arch", "rule"),
    "adr": ("amends", "supersedes"),
    "rule": ("amends", "supersedes"),
}
LINK_KEYS = {"arch": ADR.link, "rule": RULE.link, "spec": "spec", "uses": "uses", "task": "tasks", "blocks": "blocks", "areas": "areas"}


def cmd_link(args):
    """Adds links to a task, question, idea or spec, or amends/supersedes links to an ADR or business rule, in any
    state: a missing link is a fact about history, not a re-plan, and the alternative is editing frontmatter by hand."""
    proj = open_project(args)
    tasks = proj.tasks()
    files = {"task": tasks, "question": proj.questions(), "idea": proj.ideas(), "spec": proj.specs(),
             "adr": proj.records(ADR), "rule": proj.records(RULE)}
    kinds = [k for k, items in files.items() if args.slug in items]
    if args.as_ and args.as_ not in kinds:
        raise Error(f"unknown {args.as_}: {args.slug}")
    if not kinds:
        raise Error(f"unknown task, question, idea, spec, architecture decision or business rule: {args.slug}")
    if len(kinds) > 1 and not args.as_:
        raise Error(f"{args.slug} is both a {' and a '.join(kinds)}; pass --as {'|'.join(kinds)}")
    kind = args.as_ or kinds[0]
    allowed = LINKS[kind]
    given = [k for k in ("arch", "rule", "spec", "uses", "task", "blocks", "areas", "amends", "supersedes") if getattr(args, k)]
    if not given:
        raise Error("nothing to link")
    for k in given:
        if k not in allowed:
            article = "an" if kind[0] in "aeiou" else "a"
            raise Error(f"--{k} doesn't apply to {article} {kind}; {article} {kind} takes {', '.join('--' + x for x in allowed)}")
    check_areas(args.areas)
    require_records(proj, args)
    for x in [*args.spec, *args.uses]:
        if x not in files["spec"]:
            raise Error(f"unknown spec: {x}")
    for x in [*args.task, *args.blocks]:
        proj.get(x, tasks)
    item = files[kind][args.slug]
    if kind not in ("adr", "rule"):
        for k in given:
            add_links(proj, item.path, item.meta, LINK_KEYS[k], getattr(args, k))
        return
    if item.legacy:
        raise Error(f"{item.path} has no frontmatter to record links in")
    records = files[kind]
    for key, back in (("supersedes", "superseded-by"), ("amends", "amended-by")):
        olds = getattr(args, key)
        if args.slug in olds:
            raise Error(f"{args.slug} can't {key[:-1]} itself")
        for old in olds:
            if old not in records:
                raise Error(f"unknown {item.kind.label}: {old}")
            if records[old].legacy:
                raise Error(f"{records[old].path} has no frontmatter to record `{back}` in")
        add_links(proj, item.path, item.meta, key, olds)
        for old in olds:
            add_links(proj, records[old].path, records[old].meta, back, [args.slug])
            if key == "supersedes" and records[old].meta.get("status") != "superseded":
                proj.set_meta(records[old].path, "status", "superseded")
            if key == "amends":
                current = records[old].meta.get(back) or []
                warn_amended(records, old, current + [args.slug] if args.slug not in current else current)


def cmd_unlink(args):
    """Removes `amends` relations from an ADR or business rule that turned out to be a separate decision, on both sides."""
    proj = open_project(args)
    records = proj.all_records()
    for name in [args.slug, *args.amends]:
        if name not in records:
            raise Error(f"unknown architecture decision or business rule: {name}")
        if records[name].legacy:
            raise Error(f"{records[name].path} has no frontmatter to record links in")
    r = records[args.slug]
    for old in args.amends:
        if old not in (r.meta.get("amends") or []):
            raise Error(f"{args.slug} doesn't amend {old}")
    proj.set_meta(r.path, "amends", [x for x in r.meta.get("amends") or [] if x not in args.amends])
    for old in args.amends:
        proj.set_meta(records[old].path, "amended-by", [x for x in records[old].meta.get("amended-by") or [] if x != args.slug])
        print(f"{args.slug} no longer amends {old}")


SET_KINDS = {"adr": "an architecture decision", "rule": "a business rule", "spec": "a spec", "task": "a task"}
CLEAR = object()  # `sdd set --user-review` with no text; an empty text is refused instead
# rule: 2026-12-09-user-review-only-where-needed
USER_REVIEW_HELP = ("what the user checks in its PR, which then waits for their review and blocks unattended merges, whatever its risk; "
                    "only for work the user asked to review or that agents can't verify (no access to the system, nothing to run), not for risk alone")


def cmd_set(args):
    """Sets the title or areas of an ADR, business rule or spec, or the areas or user review of a task: frontmatter
    nobody is meant to edit by hand."""
    proj = open_project(args)
    if args.title is None and args.areas is None and args.user_review is None:
        raise Error("nothing to set: give --title, --areas or --user-review")
    if args.title is not None and args.user_review is not None:
        raise Error("--title and --user-review never apply to the same thing: a title is a record's or a spec's, a user review a task's")
    title = None if args.title is None else args.title.strip()
    if title == "":
        raise Error("--title can't be empty")
    if title and ("\n" in title or "\r" in title):
        raise Error("--title can't contain a newline")
    user_review = args.user_review if args.user_review is None or args.user_review is CLEAR else user_review_text(args.user_review)
    check_areas(args.areas or [])
    record = proj.all_records().get(args.name)
    found = {kind: x for kind, x in ((record and record.kind.name, record), ("spec", proj.specs().get(args.name)),
                                     ("task", proj.tasks().get(args.name))) if x}
    if args.as_ and args.as_ not in found:
        raise Error(f"unknown {args.as_}: {args.name}")
    if not found:
        raise Error(f"unknown architecture decision, business rule, spec or task: {args.name}")
    # A title is never a task's and a user review only a task's, so a name shared with a task isn't ambiguous for them.
    if title is not None and len(found) > 1 and not args.as_:
        found.pop("task", None)
    if user_review is not None and "task" in found and not args.as_:
        found = {"task": found["task"]}
    if len(found) > 1 and not args.as_:
        raise Error(f"{args.name} is both {' and '.join(SET_KINDS[k] for k in found)}; pass --as {'|'.join(found)}")
    kind = args.as_ or next(iter(found))
    item = found[kind]
    if kind == "task" and title is not None:
        raise Error("--title doesn't apply to a task; a task takes --areas or --user-review")
    if kind != "task" and user_review is not None:
        raise Error(f"--user-review applies only to a task; {args.name} is {SET_KINDS[kind]}")
    if getattr(item, "legacy", False):
        raise Error(f"{item.path} has no frontmatter to record it in")
    note = ""
    if title is not None:
        old = item.meta.get("title", "")
        proj.set_meta(item.path, "title", title)
        text = proj.read(item.path)
        body = FRONTMATTER_RE.match(text).end()
        heading = re.search(r"^# (.*)$", without_code(text[body:]), re.M)
        real = heading and text[body + heading.start(1):body + heading.end()].strip()
        if heading and real == old:
            text = text[:body + heading.start()] + f"# {title}" + text[body + heading.end():]
            proj.write(item.path, text)
        elif heading:
            note = f"; left its heading `# {real}` as it was, since it isn't the old title"
    if args.areas is not None:
        proj.set_meta(item.path, "areas", args.areas)
    if user_review is not None:
        proj.set_meta(item.path, "user-review", None if user_review is CLEAR else user_review)
    print(f"updated {args.name}{note}")


def cmd_defer(args):
    proj = open_project(args)
    q = proj.get_question(args.slug)
    if q.state != "open":
        raise Error(f"question {args.slug} is {q.state}, not open")
    tasks = proj.tasks()
    for s in args.until:
        proj.get(s, tasks)
    proj.set_meta(q.path, "revisit", args.until)
    print(f"deferred {args.slug} until {', '.join(args.until)} are done")


def cmd_spec(args):
    check_slug(args.slug)
    check_areas(args.areas)
    proj = open_project(args)
    if args.slug in proj.specs():
        raise Error(f"spec {args.slug} already exists")
    require_records(proj, args)
    path = os.path.join(proj.root, "specs", f"{args.slug}.md")
    proj.write(path, SPEC_TEMPLATE.format(title=args.title, areas=", ".join(args.areas), **link_fields(args))
               + (FEATURE_SPEC_SECTIONS if args.feature else COMPONENT_SPEC_SECTIONS))
    print(path)


def cmd_dep(args):
    proj = open_project(args)
    tasks = proj.tasks()
    if args.task not in tasks:
        ideas = proj.ideas()
        if args.task in ideas:
            return idea_dep(proj, args, ideas[args.task], tasks)
    for s in [args.task, *args.prereqs]:
        proj.get(s, tasks)
    t = tasks[args.task]
    if t.state not in STARTABLE:
        # Changing the plan of claimed or finished work behind its owner's back is how two plans
        # for the same task come about; follow-up tasks that depend on it are the way instead.
        raise Error(f"{args.task} is {t.state}: its prerequisites are fixed; plan follow-up tasks with `--after {args.task}` instead")
    after = edit_after(list(t.meta.get("after") or []), args.action, args.prereqs, args.task)
    tasks[args.task] = t._replace(meta={**t.meta, "after": after})
    check_dag(tasks)
    proj.set_meta(t.path, "after", after)


def edit_after(current, action, prereqs, slug):
    if action == "add":
        if slug in prereqs:
            raise Error("a task can't depend on itself")
        return current + [p for p in prereqs if p not in current]
    missing = [p for p in prereqs if p not in current]
    if missing:
        raise Error("no such dependencies: " + ", ".join(f"{p} -> {slug}" for p in sorted(missing)))
    return [p for p in current if p not in prereqs]


def idea_dep(proj, args, idea, tasks):
    # Ideas only wait on tasks: an idea that needs another one planned first is part of that one.
    if idea.state != "open":
        raise Error(f"idea {args.task} is {idea.state}")
    for p in args.prereqs:
        proj.get(p, tasks)
    proj.set_meta(idea.path, "after", edit_after(list(idea.meta.get("after") or []), args.action, args.prereqs, args.task))


def cmd_rm(args):
    proj = open_project(args)
    tasks = proj.tasks()
    t = proj.get(args.slug, tasks)
    if t.state not in STARTABLE:
        raise Error(f"only todo/tech-debt/bug tasks can be removed; {args.slug} is {t.state}")
    deps = Graph.from_tasks(tasks).dependents(args.slug)
    if deps:
        raise Error(f"{args.slug} is a prerequisite of: {', '.join(deps)} (remove those dependencies first)")
    waiting = sorted(s for s, i in proj.ideas().items() if args.slug in (i.meta.get("after") or []))
    if waiting:
        raise Error(f"ideas wait on {args.slug}: {', '.join(waiting)} (`sdd dep rm <idea> {args.slug}` first)")
    proj.remove(t.path)
    proj.ensure_dirs()


def cmd_ask(args):
    check_slug(args.slug)
    proj = open_project(args)
    tasks, questions = proj.tasks(), proj.questions()
    if args.slug in questions:
        raise Error(f"question {args.slug} already exists")
    for s in [*args.task, *args.blocks]:
        proj.get(s, tasks)
    require_records(proj, args)
    proj.ensure_dirs()
    path = os.path.join(proj.questions_dir, "open", f"{args.slug}.md")
    proj.write(path, QUESTION_TEMPLATE.format(title=args.title, tasks=", ".join(args.task), blocks=", ".join(args.blocks),
                                              date=today(), **link_fields(args)))
    print(path)


def cmd_answer(args):
    proj = open_project(args)
    q = proj.get_question(args.slug)
    if q.state != "open":
        raise Error(f"question {args.slug} is already answered")
    if not proj.sections(q.path).get("Answer"):
        raise Error(f"{q.path}: write the answer under `## Answer` first")
    proj.set_meta(q.path, "answered", today())
    print(proj.move(q.path, os.path.join(proj.questions_dir, "answered")))


def cmd_idea(args):
    check_slug(args.slug)
    check_areas(args.areas)
    proj = open_project(args)
    tasks = proj.tasks()
    if args.slug in proj.ideas():
        raise Error(f"idea {args.slug} already exists")
    for s in [*args.after, *args.task]:
        proj.get(s, tasks)
    require_records(proj, args)
    proj.ensure_dirs()
    path = os.path.join(proj.ideas_dir, "open", f"{args.slug}.md")
    proj.write(path, IDEA_TEMPLATE.format(title=args.title, areas=", ".join(args.areas), after=", ".join(args.after),
                                          tasks=", ".join(args.task), date=today(), **link_fields(args)))
    print(path)


def cmd_close_idea(args):
    """Closes an idea once planning turned it into tasks and ADRs (`--into`) or dropped it; either way the
    Outcome says what happened, so the idea isn't raised again as new."""
    proj = open_project(args)
    i = proj.ideas().get(args.slug)
    if not i:
        raise Error(f"unknown idea: {args.slug}")
    if i.state != "open":
        raise Error(f"idea {args.slug} is already closed")
    known = set(proj.tasks()) | set(proj.all_records()) | set(proj.specs())
    for x in args.into:
        if x not in known:
            raise Error(f"unknown task, architecture decision, business rule or spec: {x}")
    if not proj.sections(i.path).get("Outcome"):
        raise Error(f"{i.path}: write what became of it under `## Outcome` first")
    proj.set_meta(i.path, "closed", today())
    if args.into:
        proj.set_meta(i.path, "into", args.into)
    print(proj.move(i.path, os.path.join(proj.ideas_dir, "closed")))


def move_or_lost(proj, path, dest_dir, slug):
    try:
        return proj.move(path, dest_dir)
    except FileNotFoundError:
        raise Error(f"{slug} was moved by someone else meanwhile") from None


def cmd_start(args):
    ctx, proj = args.ctx, open_project(args)
    slugs = list(dict.fromkeys(args.slugs))

    def claim(p, repo):
        snapshot = p.snapshot()
        tasks, questions, records, g = snapshot.tasks, snapshot.questions, snapshot.records, snapshot.graph
        for slug in slugs:
            t = snapshot.get(slug)
            if t.state not in STARTABLE:
                raise Error(f"{slug} is {t.state}, not todo/tech-debt/bug (already claimed?)")
            blockers = not_ready(g, slug, tasks, questions, records)
            if blockers:
                raise Error(f"{slug} is waiting on: {', '.join(blockers)}")
        stamp = claim_stamp(repo)
        for slug in slugs:
            dest = move_or_lost(p, tasks[slug].path, os.path.join(p.tasks_dir, "in-progress"), slug)
            p.set_meta(dest, "claimed", stamp)
        if record:
            proj.write(record, stamp)

    record = None

    if args.merge and args.no_pr:
        raise Error("--merge needs the claim PR; drop --no-pr")
    if args.branch:
        if len(slugs) > 1:
            raise Error("--branch takes a single task")
        if proj.mode == "shared" and not args.merge:
            raise Error("--branch needs the claim on main first: add --merge, or branch once the claim PR has merged")
        code_repo = ctx.code_repo()
        if code_repo.status_porcelain().strip():
            raise Error(f"{code_repo.path} has uncommitted changes; commit or stash them before `--branch` switches branches")
    if proj.mode == "local":
        claim(proj, None)
        for slug in slugs:
            print(f"claimed {slug}")
    else:
        if len(slugs) == 1:
            slug = slugs[0]
            branch, title = f"claim/{slug}", f"Claim task {slug}"
            body = (f"Claims task `{slug}` by moving it to in-progress. Merge it before the implementation PR (branch `{slug}`) starts.\n\n"
                    "If it conflicts with main, someone else claimed the task first: close this PR.")
        else:
            listed = ", ".join(f"`{s}`" for s in slugs)
            branch = f"claim/{slugs[0]}-and-{len(slugs) - 1}-more"
            title = f"Claim tasks {', '.join(slugs)}"
            body = (f"Claims tasks {listed} by moving them to in-progress. Merge it before their implementation PRs start.\n\n"
                    "If it conflicts with main, someone else claimed one of the tasks first: close this PR.")
        repo = proj.repo
        record = claim_record(ctx, proj, branch)
        stamp = proj.read(record).strip() if proj.has(record) else None
        where = own_claim(proj, branch, slugs, stamp) if stamp else None
        if where == "merged":
            out = None
            print(f"{', '.join(slugs)}: the claim this checkout pushed earlier is on main")
            repo.delete_remote_branch(REMOTE, branch)
        elif where == "pushed":
            found = [] if args.no_pr else ctx.host(repo.path).pr_find(branch)
            out = f"pushed {branch}" if args.no_pr else found[0] if found else create_pr_for(ctx, default_branch(repo), branch, title, body, repo.path)
            print(f"{out} (the claim this checkout pushed earlier)")
        else:
            out = open_pr(ctx, proj, branch, title, body, claim, not args.no_pr)
            print(out)
        if args.merge and out:
            land(ctx, out, repo, branch=branch)
            print(f"merged {out}")
        if args.merge or where == "merged":
            with contextlib.suppress(FileNotFoundError):
                proj.remove(record)
    if args.branch:
        start_branch(code_repo, slugs[0], proj if proj.mode == "shared" and proj.repo.path == code_repo.path else None)


def claim_record(ctx, proj, branch):
    """Where this checkout keeps the stamp of the claim it pushed on `branch`: its own git dir, one per worktree, so
    `sdd start` run again after a failure (the network, a merge that didn't land) picks up its own claim instead of
    taking it for someone else's."""
    return (ctx.code_repo() if try_toplevel(ctx.vcs) else proj.repo).git_path(f"sdd-claims/{branch}")


def own_claim(proj, branch, slugs, stamp):
    """Where the claim stamped `stamp` got to: "merged" once main has it, "pushed" while only its branch does, else None."""
    repo = proj.repo
    rel = os.path.relpath(os.path.join(proj.tasks_dir, "in-progress"), repo.path)
    base = default_branch(repo)
    repo.fetch(REMOTE, base)

    def stamped(rev):
        return all(f"claimed: {stamp}" in text_at(repo, rev, f"{rel}/{s}.md") for s in slugs)

    if stamped(f"{REMOTE}/{base}"):
        return "merged"
    try:
        repo.fetch(REMOTE, f"refs/heads/{branch}")
    except VcsError:
        return None
    return "pushed" if stamped("FETCH_HEAD") else None


def start_branch(repo, slug, proj=None, attempts=3):
    """Creates and switches to the task's branch from the remote main branch, or the local one when there is
    no remote. A failed fetch is an error, not a reason to branch from a local main that may be behind.
    With `proj` (the data lives in this repo), the base must already carry the claim. A checkout already on the task's
    branch, an earlier attempt's (working.md, step 4), stays on it with its commits."""
    base = default_branch(repo)
    on_it = repo.symbolic_ref("HEAD") == slug
    if not repo.remote_url(REMOTE):
        if on_it:
            print(f"on branch {slug} already, with its commits")
            return
        repo.switch_create(slug, base)
        print(f"on branch {slug} from {base}")
        return
    start = f"{REMOTE}/{base}"
    claim = os.path.join(os.path.relpath(proj.tasks_dir, repo.path), "in-progress", f"{slug}.md") if proj else None
    for attempt in range(attempts):
        # Parallel fetches of one repo (worktrees share its refs) can fail on a ref lock; a merge that just
        # landed can take a moment to show up. Both are transient.
        failure = None
        try:
            repo.fetch(REMOTE, base)
        except VcsError as e:
            failure = e.detail
        if failure is None and (not claim or repo.cat_file_exists(f"{start}:{claim}")):
            break
        if attempt < attempts - 1:
            time.sleep((retry_seconds() or (0,))[0])
    else:
        if failure is not None:
            raise Error(f"could not fetch {start}, not branching from a possibly stale {base}:\n{failure}")
        raise Error(f"{start} doesn't have the claim ({claim}); is the claim PR merged?")
    if on_it:
        print(f"on branch {slug} already, with its commits: merge {start} into it")
        return
    repo.switch_create(slug, start)
    print(f"on branch {slug} from {start}")


def cmd_ship(args):
    """Ships the uncommitted changes under the data root (a plan, an answer) as one PR against main, from a
    throwaway worktree, so the checkout's branch and other changes stay as they are. With `--merge`, merges
    it and drops the now-redundant local changes."""
    proj = open_project(args)
    if proj.mode == "local":
        raise Error("local mode: the data isn't in a git repo, there is nothing to ship")
    if args.merge and args.no_pr:
        raise Error("--merge needs the PR; drop --no-pr")
    ctx, repo, rel = args.ctx, proj.repo, proj.rel
    changes = repo.changed_files(rel)
    if not changes:
        raise Error(f"no uncommitted changes under {rel}")

    def apply(p, _repo):
        for _, path in changes:
            dst = os.path.join(p.repo.path, path)
            if repo.is_file(path):
                repo.copy_file(path, dst)
            elif repo.lexists(dst):
                repo.remove_file(dst)
        r = invoke(["--dir", p.root, "validate"], vcs=ctx.vcs, host=ctx.given_host)
        if r.returncode != 0:
            raise Error(f"not shipped, `sdd validate` fails on the result:\n{r.stdout.strip()}{r.stderr.strip()}")

    branch = args.branch or f"ship/{slugify(args.title)}"
    out = open_pr(ctx, proj, branch, args.title, args.body or "", apply, not args.no_pr)
    print(out)
    if args.merge:
        land(ctx, out, repo, branch=branch)
        print(f"merged {out}")
        base = default_branch(repo)
        repo.fetch(REMOTE, base)
        for note in sync_with_main(repo, base, rel)[1]:
            print(note)


def cmd_release(args):
    proj = open_project(args)

    def release(p, repo):
        t = p.get(args.slug)
        if t.state != "in-progress":
            raise Error(f"{args.slug} is {t.state}, not in-progress")
        dest = move_or_lost(p, t.path, os.path.join(p.tasks_dir, "bug" if args.bug else "tech-debt" if args.tech_debt else "todo"), args.slug)
        p.set_meta(dest, "claimed", None)

    if proj.mode == "local":
        release(proj, None)
        print(f"released {args.slug}")
        return
    body = f"Releases task `{args.slug}` so someone else can pick it up."
    print(open_pr(args.ctx, proj, f"release/{args.slug}", f"Release task {args.slug}", body, release, not args.no_pr))


def cmd_done(args):
    proj = open_project(args)

    def finish(p, repo):
        t = p.get(args.slug)
        if t.state != "in-progress":
            raise Error(f"{args.slug} is {t.state}, not in-progress")
        return move_or_lost(p, t.path, os.path.join(p.tasks_dir, "done", today()), args.slug)

    # When the data lives in the code repo, the move rides along in the implementation PR. In a
    # separate data repo it can't, so it becomes its own PR there once the code has merged.
    if proj.mode == "local" or proj.repo.path == try_toplevel(args.ctx.vcs):
        print(finish(proj, None))
        return
    if args.merge and args.no_pr:
        raise Error("--merge needs the PR; drop --no-pr")
    body = f"Marks task `{args.slug}` done; its implementation PR (branch `{args.slug}`) has merged."
    branch = f"done/{args.slug}"
    out = open_pr(args.ctx, proj, branch, f"Finish task {args.slug}", body, finish, not args.no_pr)
    print(out)
    if args.merge:
        land(args.ctx, out, proj.repo, branch=branch)
        print(f"merged {out}")


def cmd_escalate(args):
    """Marks a light task whose review found more than lows: its fix went to the default model. Not committed: the fix worker does."""
    proj = open_project(args)
    t = proj.get(args.slug)
    if t.meta.get("worker") != "light":
        raise Error(f"{args.slug} isn't a light task (`worker: light`): there is nothing to escalate")
    if t.state not in ("in-progress", "done"):
        raise Error(f"{args.slug} is {t.state}: only a task with a PR is escalated")
    if args.round < 1:
        raise Error("--round is the review's round, from 1")
    if t.meta.get("escalated"):  # the first round stays: the orchestrator may ask again before the mark reaches its checkout
        print(f"{args.slug} is already escalated (round {t.meta['escalated']})")
        return
    proj.set_meta(t.path, "escalated", args.round)
    print(f"escalated {args.slug}: round {args.round}")


def cmd_orchestrate(args):
    if args.dir:
        raise Error("orchestrate runs on the repo's own data: drop --dir")
    command = [sys.executable, os.path.normpath(os.path.join(HERE, "..", "..", "bin", "sdd-orchestrate")), *args.rest]
    if not args.ctx.in_process:
        os.execv(sys.executable, command)
    r = subprocess.run(command, cwd=args.ctx.vcs.path, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    return r.returncode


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
        """The value a parse gave it; a list argument as a fresh list, so the function may keep or change it."""
        value = getattr(ns, self.attr)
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
    add_help: bool = True
    exit_code: Callable[[Any], int] | None = None  # for a result that fails the command without an error
    main_files: Callable[[Project], Any] | None = None  # with --main, the data as main has it, read without a worktree
    main_flag: bool = False  # also takes --main after the command's name


# What a command's function gets from where it runs rather than from its arguments: the data root (`--dir`, else the repo's
# configuration) as a `Project` or read once as a `Snapshot`, the directory it runs in as a `Vcs`, the repo there, the
# repo's host, and `--dir` itself.
CONTEXT_PARAMS = ("proj", "snapshot", "vcs", "code_repo", "host", "data_dir")
MAIN_ONLY = "--main is for read-only commands (ready, show, brief, list, context, checks, questions, blockers, validate, ...)"


class Lazy:
    """What `make()` returns, made when first used: a command reaches the repo or the host only on the paths that need
    them, and fails there as it would have."""

    def __init__(self, make):
        self._make, self._made = make, None

    def __getattr__(self, name):
        if self._made is None:
            self._made = self._make()
        return getattr(self._made, name)


def context_values(names, ctx, data_dir, snapshot=None):
    values, proj = {}, None
    for name in names:
        if name == "snapshot" and snapshot is not None:
            values[name] = snapshot
        elif name in ("proj", "snapshot"):
            proj = proj or Project.open(ctx.vcs, data_dir)
            values[name] = proj if name == "proj" else proj.snapshot()
        elif name == "vcs":
            values[name] = ctx.vcs
        elif name == "data_dir":
            values[name] = data_dir
        elif name == "code_repo":
            values[name] = Lazy(ctx.code_repo)
        elif name == "host":
            values[name] = Lazy(lambda: ctx.host(ctx.code_repo().path))
    return values


def call(spec, kwargs, ctx, data_dir, snapshot=None):
    names = [n for n in inspect.signature(spec.fn).parameters if n in CONTEXT_PARAMS and n not in kwargs]
    return spec.fn(**context_values(names, ctx, data_dir, snapshot), **kwargs)


def run_spec(spec, ns, ctx, out, err):
    main = getattr(ns, "main", False)
    if main and not (spec.allows_main(ns) if callable(spec.allows_main) else spec.allows_main):
        raise Error(MAIN_ONLY)
    kwargs = {**dict(spec.fixed_kwargs), **{a.param: a.value(ns) for a in spec.args}}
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
    n, escalated = e["light"], e["escalated"]
    write_lines(out, [f"light: {n} done, {len(escalated)} escalated ({int(100 * len(escalated) / n + 0.5) if n else 0}%)",
                      *("\t".join([x["slug"], x["round"], x["title"]]) for x in escalated)])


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


COMMANDS = (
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
                help="paths outside the data root that no check reads, as git pathspecs from the repo root (README.md '*/README.md'); "
                     "never Markdown that code reads, such as a prompt or a template"),
    ), lambda c, out, err: write_lines(out, ["\n  ".join([c["kind"], *c["items"]])]),
        help="what a range of commits changed, to tell which checks to run again: code (with the files), tasks (only the data root and --docs paths, "
             "but tasks left todo, tech-debt, bug or in-progress: finished, deleted or renamed) or docs"),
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
    CommandSpec("ideas", ops.ideas, (
        ArgSpec(("--ready",), "ready", action="store_true", help="only the open ideas whose prerequisites are done"),
        ArgSpec(("--area",), "area", nargs="+", action="extend", metavar="AREA", help="only ideas in these areas (prefix match)"),
        ArgSpec(("--all",), "include_all", action="store_true", help="include closed ideas"),
    ), lambda rows, out, err: write_lines(out, ("\t".join([i["slug"], i["state"], i["title"], ",".join(i["areas"]), i["raised"]]) for i in rows)),
        help="list open ideas, ready to plan first, then oldest: slug, state (ready, waiting on <tasks>, closed), title, areas, raised", allows_main=True),
    CommandSpec("validate", ops.validate, format_text=validate_text,
                help="check task, question and idea files: frontmatter, dependencies form a DAG, references exist", allows_main=True,
                exit_code=lambda v: 1 if v.errors else 0),
    CommandSpec("render", ops.render, (ArgSpec(("--hide-done",), "hide_done", action="store_true"),), render_text,
                help="print the dependency graph as styled DOT (pipe to `dot -Tsvg`)", allows_main=True),
)
SPECS = {spec.name: spec for spec in COMMANDS}


def add_command(sub, spec):
    s = sub.add_parser(spec.name, help=spec.help, add_help=spec.add_help)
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
    """Built once per process: it takes longer than most commands `invoke()` runs. The commands not yet declared in
    `COMMANDS` share their `default=[]` lists across parses, so none changes one of its arguments in place."""
    p = argparse.ArgumentParser(prog="sdd", description=__doc__.split("\n")[0])
    p.add_argument("--dir", metavar="PATH", help="use the data root at PATH instead of the repo's configuration")
    p.add_argument("--main", action="store_true", help="read the data as the remote main branch has it, not this checkout (shared mode, read-only commands)")
    sub = p.add_subparsers(dest="cmd", required=True)
    add = lambda name: add_command(sub, SPECS[name])

    s = sub.add_parser("init", help="set up the task workflow for this repo (with --dir: only create the layout there)")
    s.add_argument("path", nargs="?", help="data root: relative to the repo root, or any path with --local (default: the current one, else docs)")
    s.add_argument("--local", action="store_true", help="keep the data outside the repo, configured only in this clone's git config")
    s.add_argument("--agent-file", choices=AGENT_FILES, help="which agent file gets the instructions section (default: the one that has it, else the first that exists, else AGENTS.md)")
    s.add_argument("--host", choices=HOSTS, help="the repo's hosting service (hosting.md; default github); kept when not given")
    s.add_argument("--merge-method", choices=MERGE_METHODS, help="how PRs merge (default squash); kept when not given")
    s.add_argument("--auto-merge", choices=["yes", "no"], help="yes: ask the host to merge once the PR's required checks pass, through the merge queue "
                   "if the branch has one; kept when not given")
    for slot, what in (("default", "workers, reviewers and the rest"), ("light", "workers of tasks marked light"), ("stronger", "workers and reviewers from round 4 on")):
        s.add_argument(f"--model-{slot}", metavar="MODEL", help=f"the model orchestrated runs use for {what} (orchestrating.md, \"Models\"); `none` drops it; kept when not given")
    s.add_argument("--review-area", nargs="+", action="extend", metavar="AREA", help="the areas whose PRs orchestrated runs approve and leave to the user, each with what's under it "
                   "(orchestrating.md, \"Merge\"); replaces the ones set; `none` drops them; kept when not given")
    s.add_argument("--push-dropped", choices=PUSH_DROPPED, help="what orchestrated runs push of a dropped task's work (orchestrating.md, \"Dropped tasks\"): "
                   "its commits (the default), all of it with the WIP commit of its uncommitted changes, or nothing; kept when not given")
    s.set_defaults(fn=cmd_init)

    add("config")
    add("root")
    add("stale")
    add("changes")

    s = sub.add_parser("new", help="create a task in todo (or tech-debt, or bug)")
    s.add_argument("slug")
    s.add_argument("--title", required=True)
    kind = s.add_mutually_exclusive_group()
    kind.add_argument("--tech-debt", action="store_true")
    kind.add_argument("--bug", action="store_true", help="something that works wrong today, as against planned work or a shortcut")
    s.add_argument("--areas", nargs="+", action="extend", default=[], metavar="AREA", help="the narrowest areas its change falls in, as for ADRs (`sdd areas`)")
    s.add_argument("--after", nargs="+", action="extend", default=[], metavar="PREREQ", help="tasks that must be done first")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR", help="architecture decisions (file name without .md)")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE", help="business rules it must respect (file name without .md)")
    s.add_argument("--spec", nargs="+", action="extend", default=[], metavar="SPEC", help="specs it implements or changes")
    s.add_argument("--uses", nargs="+", action="extend", default=[], metavar="SPEC", help="specs of components it relies on without changing them: `sdd brief` prints only their summary")
    s.add_argument("--needs", nargs="+", action="extend", default=[], metavar="WHAT", help="what an agent can't provide on its own (e.g. user, secret); `sdd ready` shows it and orchestrated runs skip the task")
    s.add_argument("--light", action="store_true", help="a very simple task: sets `worker: light`, so its worker runs on a cheaper model (`sdd ready` shows it)")
    s.add_argument("--user-review", metavar="TEXT", help=USER_REVIEW_HELP)
    s.set_defaults(fn=cmd_new)

    for kind, what, create_help in ((ADR, "decisions", "create an architecture decision record dated today"),
                                    (RULE, "rules", "create a business rule dated today: a product rule later features must respect")):
        s = sub.add_parser(kind.name, help=create_help)
        s.add_argument("slug")
        s.add_argument("--title", required=True)
        s.add_argument("--areas", nargs="+", action="extend", default=[], metavar="AREA", help="areas it belongs to, generic to specific with slashes (e.g. backend/auth)")
        s.add_argument("--supersedes", nargs="+", action="extend", default=[], metavar=kind.name.upper(), help=f"{what} it replaces entirely; they get `superseded-by` and status superseded")
        s.add_argument("--amends", nargs="+", action="extend", default=[], metavar=kind.name.upper(), help=f"{what} it changes in part; they get `amended-by` and otherwise stand. Discouraged: restate the old one in place instead")
        s.set_defaults(fn=cmd_record, kind=kind)

    s = sub.add_parser("accept", help="mark proposed architecture decisions or business rules accepted (the plan is agreed)")
    s.add_argument("names", nargs="+", metavar="NAME", help="file names without .md")
    s.set_defaults(fn=cmd_accept)

    s = sub.add_parser("retire", help="retire architecture decisions or business rules that recorded a detail, not a decision: they leave force and point at the specs that describe it; "
                       "--delete removes an outdated one that adds nothing, and the links to it from the data root's files")
    s.add_argument("names", nargs="+", metavar="NAME", help="file names without .md")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--into", nargs="+", action="extend", default=[], metavar="SPEC", help="the specs that now describe the detail")
    g.add_argument("--delete", action="store_true", help="delete the files, in any status, and unlink them from live tasks, specs, open questions and ideas "
                   "and from other records; done tasks, answered questions and closed ideas keep the names as history. Links to "
                   "the files from markdown under the data root become their text")
    s.set_defaults(fn=cmd_retire)

    add("adrs")
    add("rules")

    s = sub.add_parser("spec", help="create a living spec in specs/: how something is, kept current by the PRs that change it")
    s.add_argument("slug")
    s.add_argument("--title", required=True)
    s.add_argument("--areas", nargs="+", action="extend", default=[], metavar="AREA")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR", help="the decisions behind it")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE", help="the business rules it introduces or respects")
    s.add_argument("--feature", action="store_true", help="a planned feature's description: Goal, How it works and Shape sections")
    s.set_defaults(fn=cmd_spec)

    add("areas")
    add("context")
    add("checks")

    s = sub.add_parser("link", help="add links to a task (--arch, --rule, --spec, --uses), a question (--task, --blocks, --arch, --rule), an idea (--task, --arch, --rule, --areas), a spec (--arch, --rule), or an ADR or business rule (--amends, --supersedes) in any state, instead of editing frontmatter by hand")
    s.add_argument("slug", help="a task, question, idea, spec, architecture decision or business rule")
    s.add_argument("--as", dest="as_", choices=list(LINKS), help="what the slug names, when several kinds share it")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE")
    s.add_argument("--spec", nargs="+", action="extend", default=[], metavar="SPEC")
    s.add_argument("--uses", nargs="+", action="extend", default=[], metavar="SPEC")
    s.add_argument("--task", nargs="+", action="extend", default=[], metavar="TASK")
    s.add_argument("--blocks", nargs="+", action="extend", default=[], metavar="TASK")
    s.add_argument("--areas", nargs="+", action="extend", default=[], metavar="AREA")
    s.add_argument("--amends", nargs="+", action="extend", default=[], metavar="ADR")
    s.add_argument("--supersedes", nargs="+", action="extend", default=[], metavar="ADR")
    s.set_defaults(fn=cmd_link)

    s = sub.add_parser("unlink", help="remove amends relations from an ADR or business rule that turned out to be a separate decision, on both sides")
    s.add_argument("slug", metavar="RECORD")
    s.add_argument("--amends", nargs="+", action="extend", required=True, metavar="OLD", help="the records it no longer amends")
    s.set_defaults(fn=cmd_unlink)

    s = sub.add_parser("set", help="set the title (and the matching `# ` heading) or replace the areas of an ADR, business rule or spec, or replace the areas "
                       "or the user review of a task in any state")
    s.add_argument("name", help="an architecture decision, business rule, spec or task")
    s.add_argument("--as", dest="as_", choices=list(SET_KINDS), help="what the name is, when several kinds share it")
    s.add_argument("--title", help="not for a task")
    s.add_argument("--areas", nargs="*", action="extend", metavar="AREA", help="the new areas, replacing the current ones; none clears them")
    s.add_argument("--user-review", nargs="?", const=CLEAR, metavar="TEXT", help="only for a task: " + USER_REVIEW_HELP + "; no text removes it")
    s.set_defaults(fn=cmd_set)

    s = sub.add_parser("dep", help="add or remove dependencies: TASK (or an open idea) depends on PREREQs")
    s.add_argument("action", choices=["add", "rm"])
    s.add_argument("task", help="a task, or an open idea: it is ready to plan once its prerequisites are done")
    s.add_argument("prereqs", nargs="+")
    s.set_defaults(fn=cmd_dep)

    s = sub.add_parser("rm", help="delete a todo/tech-debt/bug task that nothing depends on")
    s.add_argument("slug")
    s.set_defaults(fn=cmd_rm)

    add("list")
    add("ready")
    add("show")
    add("brief")
    add("round")

    s = sub.add_parser("escalate", help="record that a light task's review found more than lows in a round, so its fix went to the default model: sets `escalated`, uncommitted")
    s.add_argument("slug")
    s.add_argument("--round", type=int, required=True, metavar="N", help="the review's round")
    s.set_defaults(fn=cmd_escalate)

    add("escalations")
    add("cost")
    add("doc")

    s = sub.add_parser("ask", help="record an open question, linked to the tasks and ADRs it concerns")
    s.add_argument("slug")
    s.add_argument("--title", required=True)
    s.add_argument("--task", nargs="+", action="extend", default=[], metavar="TASK", help="tasks the question came up in or concerns")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR", help="architecture decisions it touches (file name without .md)")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE", help="business rules it touches (file name without .md)")
    s.add_argument("--blocks", nargs="+", action="extend", default=[], metavar="TASK", help="tasks that can't start until it's answered")
    s.set_defaults(fn=cmd_ask)

    add("questions")
    add("blockers")

    s = sub.add_parser("defer", help="hide an open question from the default list until the given tasks are done")
    s.add_argument("slug")
    s.add_argument("--until", nargs="+", action="extend", required=True, metavar="TASK")
    s.set_defaults(fn=cmd_defer)

    s = sub.add_parser("answer", help="mark a question answered once its `## Answer` section is written")
    s.add_argument("slug")
    s.set_defaults(fn=cmd_answer)

    s = sub.add_parser("idea", help="record an idea for a later planning session: never startable, found by `sdd context` in its areas")
    s.add_argument("slug")
    s.add_argument("--title", required=True)
    s.add_argument("--areas", nargs="+", action="extend", default=[], metavar="AREA", help="areas it belongs to, as for ADRs (`sdd areas`)")
    s.add_argument("--after", nargs="+", action="extend", default=[], metavar="TASK", help="tasks that must be done before it can be planned")
    s.add_argument("--task", nargs="+", action="extend", default=[], metavar="TASK", help="tasks it came up in or concerns")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR", help="architecture decisions it touches (file name without .md)")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE", help="business rules it touches (file name without .md)")
    s.set_defaults(fn=cmd_idea)

    add("ideas")

    s = sub.add_parser("close-idea", help="close an idea once its `## Outcome` says what planning made of it (planned, or dropped and why)")
    s.add_argument("slug")
    s.add_argument("--into", nargs="+", action="extend", default=[], metavar="ITEM", help="the tasks, ADRs, business rules and specs it was planned into")
    s.set_defaults(fn=cmd_close_idea)

    add("validate")
    add("render")

    s = sub.add_parser("start", help="claim ready tasks: opens one claim PR against main (local mode: moves them directly)")
    s.add_argument("slugs", nargs="+", metavar="slug")
    s.add_argument("--no-pr", action="store_true", help="only push the claim branch, don't open its PR")
    s.add_argument("--merge", action="store_true", help="merge the claim PR and wait until it is on main; fails if the host refuses it or it doesn't land")
    s.add_argument("--branch", action="store_true", help="then create and switch to branch <slug> from the remote main in this checkout (single task only)")
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("ship", help="commit the uncommitted changes under the data root on a branch from main and open a PR (planning, answers)")
    s.add_argument("--title", required=True, help="the commit and PR title")
    s.add_argument("--body", help="the PR description")
    s.add_argument("--branch", metavar="NAME", help="branch name (default: ship/<title slug>)")
    s.add_argument("--merge", action="store_true", help="merge it, wait until it is on main and drop the shipped changes from this checkout")
    s.add_argument("--no-pr", action="store_true", help="only push the branch, don't open its PR")
    s.set_defaults(fn=cmd_ship)

    s = sub.add_parser("release", help="un-claim an in-progress task: opens a release PR (local mode: moves it directly)")
    s.add_argument("slug")
    kind = s.add_mutually_exclusive_group()
    kind.add_argument("--tech-debt", action="store_true", help="move it to tech-debt instead of todo")
    kind.add_argument("--bug", action="store_true", help="move it to bug instead of todo")
    s.add_argument("--no-pr", action="store_true", help="only push the release branch, don't open its PR")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("orchestrate", add_help=False, help="run ready tasks end to end with headless agents (`sdd-orchestrate`, next to this file; "
                       "`sdd orchestrate --help` for its commands)")
    s.add_argument("rest", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_orchestrate)

    s = sub.add_parser("done", help="move an in-progress task to done/<today> (separate data repo: opens a PR there)")
    s.add_argument("slug")
    s.add_argument("--no-pr", action="store_true", help="only push the done branch, don't open its PR")
    s.add_argument("--merge", action="store_true", help="separate data repo: merge the PR and wait until it is on main")
    s.set_defaults(fn=cmd_done)

    s = sub.add_parser("host", help="one operation on the hosting service the repo's `sdd-host:` line names (hosting.md): "
                       + "; ".join(f"{v} {' '.join(f'[{n[:-1]}]' if n.endswith('?') else f'<{n}>' for n in names)}" for v, names in HOST_VERBS.items()))
    s.add_argument("verb", choices=HOST_VERBS)
    s.add_argument("args", nargs="*")
    s.set_defaults(fn=cmd_host)

    return p


def dispatch(argv, ctx):
    """Runs one command and returns its exit code; argparse exits by itself on `--help` and on arguments it refuses."""
    args = build_parser().parse_args(argv)
    try:
        if "declared" in args:
            return run_spec(args.declared, args, ctx, sys.stdout, sys.stderr)
        if args.main:
            raise Error(MAIN_ONLY)
        args.ctx = ctx
        return args.fn(args) or 0
    except Unreachable as e:
        print(f"sdd: {e}", file=sys.stderr)
        return EXIT_UNREACHABLE
    except Error as e:
        print(f"sdd: {e}", file=sys.stderr)
        return 1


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
