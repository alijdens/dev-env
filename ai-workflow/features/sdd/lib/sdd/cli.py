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
import datetime
import functools
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections import namedtuple

from .errors import EXIT_UNREACHABLE, Error, Unreachable, retry_seconds
from .ports import HOSTS, GitVcs, VcsError
from .project import (ADR, ADR_FULL_ONLY, ADR_MAX_LINES, AGENT_FILES, AMENDMENTS_MAX, ANSWERED_FULL_ONLY, BRIEF_MAX, CHECKS_AREA_MAX, CHECKS_MAX,
                      CHECKS_SECTION, CITE_MAX_BYTES, CITE_RE, COMPONENT_SPEC_SECTIONS, DATE_RE, DEPENDENT_FULL_ONLY, FEATURE_SPEC_SECTIONS,
                      FRONTMATTER_RE, GUIDANCE_RE, IDEA_TEMPLATE, KINDS, LIVE_STATUSES, LOCAL_KEY, MARKER_RE, OPEN_STATES, PROJECT_DOCS,
                      QUESTION_TEMPLATE, RECORD_RE, RECORD_STATUSES, RULE, RULES_LISTED, SLUG_RE, SPEC_TEMPLATE, STARTABLE, SUMMARY_MAX_LINES,
                      TASK_TEMPLATE, Graph, Idea, Loaded, Project, Question, RevProject, Task, area_matches, check_areas, check_dag, check_slug,
                      consolidation_candidates, deferred, downstream, drop_links, find_task, frozen_wording, idea_state, idea_waiting, in_force,
                      link_targets, linked_records, not_ready, open_blockers, parse_frontmatter, read_marker, record_refs, resolve, retired_as,
                      review_checks, spaced_areas, split_sections, stale_question, task_specs, try_toplevel, unaccepted, unmet, without_code)

REMOTE = "origin"
# This package's directory: lib/sdd of the feature, or of the rendered install.
HERE = os.path.dirname(os.path.realpath(__file__))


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
        name, method, auto = host_config(self)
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


def default_branch(repo):
    head = repo.symbolic_ref(f"refs/remotes/{REMOTE}/HEAD")
    if head:
        return head.split("/", 1)[1]
    # origin/HEAD only exists after a clone; `git remote add` leaves it unset, so ask the remote.
    return repo.remote_head(REMOTE) or "main"


@contextlib.contextmanager
def throwaway_worktree(repo, rev):
    """A `Vcs` at a detached worktree of `rev`, gone afterwards."""
    tmp = tempfile.mkdtemp(prefix="tasks-")
    try:
        repo.worktree_add(tmp, rev)
        yield repo.for_path(tmp)
    finally:
        repo.worktree_remove(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def project_in(proj, worktree):
    """The same data root in a worktree of its repo."""
    return Project(worktree, os.path.normpath(os.path.join(worktree.path, proj.rel)), proj.mode)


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


def sync_with_main(repo, base, rel):
    """Drops uncommitted changes under `rel` that already match the remote main branch and fast-forwards
    the checkout when nothing else stands in the way. Returns the paths it kept because they differ.

    A session that ships its work through a worktree, or pulls a merged file in by hand, leaves the
    checkout with changes identical to main; `stale` then fails although nothing would be lost.
    """
    target = f"{REMOTE}/{base}"
    kept = []
    for _, path in repo.changed_files(rel):
        on_main = repo.rev_parse(f"{target}:{path}", check=False)
        if on_main:
            if repo.is_file(path) and repo.hash_object(path) == on_main:
                repo.checkout_paths(target, path)
                print(f"dropped {path}: same as {target}")
                continue
        elif not repo.lexists(path):
            repo.rm_cached(path)
            print(f"dropped {path}: deleted on {target} too")
            continue
        kept.append(path)
        print(f"kept {path}: differs from {target}")
    if not kept:
        branch = repo.symbolic_ref("HEAD")
        if branch != base:
            print(f"on {branch or 'a detached HEAD'}, not {base}: not fast-forwarding")
        else:
            try:
                repo.merge_ff_only(target)
            except VcsError as e:
                print(f"could not fast-forward to {target}:\n{e.detail}")
    return kept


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


HOST_RE = re.compile(r"^sdd-host:\s*(\S+)\s*$", re.M)
MERGE_RE = re.compile(r"^sdd-merge:\s*(\S+)((?:[ \t]+\S+)*)[ \t]*$", re.M)
MERGE_METHODS = ("squash", "merge", "rebase")
MODELS_RE = re.compile(r"^sdd-models:[ \t]*(.*?)[ \t]*$", re.M)
MODEL_SLOTS = ("default", "light", "stronger")
REVIEW_AREAS_RE = re.compile(r"^sdd-review-areas:[ \t]*(.*?)[ \t]*$", re.M)
PUSH_DROPPED_RE = re.compile(r"^sdd-push-dropped:[ \t]*(.*?)[ \t]*$", re.M)
# What a run pushes of a dropped task's work (orchestrating.md, "Dropped tasks"); the first is the built-in default.
PUSH_DROPPED = ("committed", "all", "none")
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


def pr_number(text):
    """A PR's number from its URL or from the number itself: the last number in it."""
    m = re.search(r"(\d+)\D*$", str(text).strip())
    if not m:
        raise Error(f"no PR number in {text!r}")
    return int(m.group(1))


def agent_files_text(ctx):
    """The agent files of the checkout sdd runs in, where setup records the repo's settings."""
    top = try_toplevel(ctx.vcs)
    if not top:
        return ""
    repo = ctx.vcs.for_path(top)
    return "".join(repo.read_file(name) + "\n" for name in AGENT_FILES if repo.is_file(name))


def parse_models(value):
    models = {}
    for part in value.split():
        slot, sep, model = part.partition("=")
        if not sep or slot not in MODEL_SLOTS or not model:
            raise Error(f"`sdd-models: {value}`: give any of {' '.join(f'{s}=<model>' for s in MODEL_SLOTS)}")
        models[slot] = model
    return models


def models_config(ctx):
    """The models the repo's orchestrated runs use per slot (orchestrating.md, "Models"), from its `sdd-models:` line."""
    m = MODELS_RE.search(agent_files_text(ctx))
    return parse_models(m.group(1)) if m else {}


def parse_review_areas(value):
    areas = value.split()
    check_areas(areas)
    return areas


def review_areas_config(ctx):
    """The areas whose PRs the repo's orchestrated runs leave to the user (orchestrating.md, "Merge"), from its `sdd-review-areas:` line."""
    m = REVIEW_AREAS_RE.search(agent_files_text(ctx))
    return parse_review_areas(m.group(1)) if m else []


def parse_push_dropped(value):
    if value not in PUSH_DROPPED:
        raise Error(f"`sdd-push-dropped: {value}`: give one of {', '.join(PUSH_DROPPED)}")
    return value


def push_dropped_config(ctx):
    """What the repo's orchestrated runs push of a dropped task's work, from its `sdd-push-dropped:` line, or None."""
    m = PUSH_DROPPED_RE.search(agent_files_text(ctx))
    return parse_push_dropped(m.group(1)) if m else None


def host_config(ctx):
    """(host, merge method, auto) from the agent-file section of the checkout sdd runs in, where setup records how
    the repo's PRs land. Without them: GitHub, squash, merged at once."""
    text = agent_files_text(ctx)
    name, merge = HOST_RE.search(text), MERGE_RE.search(text)
    name = name.group(1) if name else "github"
    if name not in HOSTS:
        raise Error(f"`sdd-host: {name}`: the workflow supports {', '.join(HOSTS)}")
    method, flags = (merge.group(1), merge.group(2).split()) if merge else ("squash", [])
    if method not in MERGE_METHODS or any(f != "auto" for f in flags):
        raise Error(f"`sdd-merge: {merge.group(0).split(':', 1)[1].strip()}`: give one of {', '.join(MERGE_METHODS)}, optionally followed by `auto`")
    return name, method, "auto" in flags


def cmd_config(args):
    ctx = args.ctx
    host_name, method, auto = host_config(ctx)
    data = {"host": host_name, "merge_method": method, "auto_merge": auto, "models": models_config(ctx), "review_areas": review_areas_config(ctx),
            "push_dropped": push_dropped_config(ctx)}
    if args.json:
        print(json.dumps(data))
        return
    print(f"host: {host_name}\nmerge: {method}{' auto' if auto else ''}")
    for slot, model in data["models"].items():
        print(f"model {slot}: {model}")
    if data["review_areas"]:
        print(f"review areas: {' '.join(data['review_areas'])}")
    if data["push_dropped"]:
        print(f"push dropped: {data['push_dropped']}")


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


# --- review and decision markers on a PR ---------------------------------------------------


Marker = namedtuple("Marker", "kind id body fields")
MARKER_LINE_RE = re.compile(r"^<!--\s*(sdd-review|sdd-decisions)\s+(.*?)\s*-->$")
# A review past this many rounds without approval goes to the user; from `STRONGER_FROM` on, agents run on the stronger model.
ROUND_CAP = 5
STRONGER_FROM = 4
RISKS = ("low", "medium", "high", "critical")


def find_pr(host, slug):
    """The number of the open PR whose head branch is `slug`."""
    numbers = host.pr_find(slug)
    if len(numbers) != 1:
        raise Error(f"no open PR with head branch {slug}" if not numbers else f"several open PRs have head branch {slug}: " + ", ".join(f"#{n}" for n in numbers))
    return numbers[0]


def pr_markers(host, number):
    """The PR's comments whose first line is an sdd-review or sdd-decisions marker, oldest first."""
    markers = []
    for c in host.comment_list(number):
        body = c["body"]
        m = MARKER_LINE_RE.match(body.split("\n", 1)[0].strip())
        if m:
            markers.append(Marker(m.group(1), c["id"], body, dict(kv.split("=", 1) for kv in m.group(2).split() if "=" in kv)))
    return markers


def marker_field(m, key):
    value = m.fields.get(key)
    if not value:
        raise Error(f"comment {m.id}: the {m.kind} marker has no {key}=")
    return value


def marker_round(m):
    value = marker_field(m, "round")
    if not value.isdigit():
        raise Error(f"comment {m.id}: the {m.kind} marker's round={value} isn't a number")
    return int(value)


def review_counts(m):
    """(critical, high, medium, low) of a review marker."""
    raw = m.fields.get("findings")
    if raw is None:
        raise Error(f"comment {m.id}: the sdd-review marker has no findings= (a review posted before `sdd round` counted them)")
    counts = raw.split("/")
    if len(counts) != 4 or not all(c.isdigit() for c in counts):
        raise Error(f"comment {m.id}: the sdd-review marker's findings={raw} must be <critical>/<high>/<medium>/<low>")
    return tuple(map(int, counts))


def decided_review(markers, decisions):
    """The review a decisions marker answers: the one it names, else the latest of its round."""
    reviews = [m for m in markers if m.kind == "sdd-review"]
    named = [m for m in reviews if str(m.id) == decisions.fields.get("review")]
    found = named or [m for m in reviews if marker_round(m) == marker_round(decisions)]
    if not found:
        raise Error(f"comment {decisions.id}: no sdd-review comment for the sdd-decisions marker's round {marker_round(decisions)}")
    return found[-1]


def fixes_range(markers):
    """`<commit the review names>..<commit the decisions name>` when the latest marker is a decisions one, else None."""
    if not markers or markers[-1].kind != "sdd-decisions":
        return None
    return f"{marker_field(decided_review(markers, markers[-1]), 'commit')}..{marker_field(markers[-1], 'commit')}"


# Lows aren't worth a review round of their own, but a fix of them that grows past this is no longer small enough to land unreviewed.
FINAL_FIX_LINES = 20


def small_final_fix(repo, review, decisions):
    """Whether a final fix lands without a re-review: it left no low unfixed, changed something, adds no file and changes at most
    `FINAL_FIX_LINES` lines, leaving out the files `.gitattributes` marks `linguist-generated` (a regenerated catalog is the checks'
    work, not the fix's). Anything it can't tell goes to a re-review."""
    if decisions.fields.get("unfixed") != "0":
        return False
    base, head = marker_field(review, "commit"), marker_field(decisions, "commit")
    missing = [c for c in (base, head) if not repo.cat_file_exists(f"{c}^{{commit}}")]
    if missing:
        with contextlib.suppress(VcsError):  # a commit still missing fails the ancestry check below
            repo.fetch(REMOTE, *missing)
    if not repo.merge_base_is_ancestor(base, head):
        return False  # a rewritten branch, or a commit out of reach: what the fix changed can't be told from the rest
    counts, new, main = [], set(), None
    for commit in repo.rev_list(f"{base}..{head}", first_parent=True):
        parents = repo.parents(commit)
        if len(parents) > 1:
            # Merging main in brings main's changes, not the fix's, but only when it is main that is merged and git merges it to
            # the same tree on its own: another branch merged, or a conflict resolved by hand (even by taking one side), is the fix's.
            main = main or f"{REMOTE}/{default_branch(repo)}"
            if len(parents) != 2 or not repo.merge_base_is_ancestor(parents[1], main):
                return False
            tree, conflicts = repo.merge_tree(*parents)
            if conflicts or tree != repo.rev_parse(f"{commit}^{{tree}}"):
                return False
            continue
        counts += repo.diff_numstat(parents[0], commit)
        new |= set(repo.diff_names(parents[0], commit, added=True))
    if not counts:
        return False
    # The reviewed commit's attributes: a fix can't take its own lines out of the count by marking them generated.
    attrs = repo.check_attr("linguist-generated", {path for _, _, path in counts}, source=base)
    if attrs is None:
        return False
    generated = {path for path, value in attrs.items() if value in ("set", "true")}
    counted = [(a, d) for a, d, path in counts if path not in generated]
    if new - generated or not all(a.isdigit() and d.isdigit() for a, d in counted):  # a binary file counts as "-"
        return False
    return sum(int(a) + int(d) for a, d in counted) <= FINAL_FIX_LINES


def slugify(text, limit=40):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")[:limit].rstrip("-") or "changes"


# --- project docs --------------------------------------------------------------------------


def doc_status(files, name):
    """Returns (status, issues): missing, draft (template guidance left or sections empty) or ok."""
    _, max_lines, template = PROJECT_DOCS[name]
    path = files.doc_path(name)
    if not files.has(path):
        return "missing", []
    text = files.read(path)
    issues = []
    if GUIDANCE_RE.search(text):
        issues.append("still has template guidance comments")
    body = split_sections(text)
    for heading in sections_of(template):
        if heading not in body:
            issues.append(f"missing `## {heading}` section")
        elif not GUIDANCE_RE.sub("", body[heading]).strip():
            issues.append(f"empty `## {heading}` section")
    lines = len(text.splitlines())
    if lines > max_lines:
        issues.append(f"{lines} lines, over the {max_lines}-line limit: it should fit in one read")
    return ("draft" if issues else "ok"), issues


def sections_of(template):
    return [line[3:].strip() for line in template.splitlines() if line.startswith("## ")]


def cmd_doc(args):
    proj = open_project(args)
    if args.action == "new":
        if not args.name:
            raise Error(f"doc new needs a name: {', '.join(PROJECT_DOCS)}")
        path = proj.doc_path(args.name)
        if proj.vcs.exists(path) and not args.force:
            raise Error(f"{path} already exists (--force overwrites it)")
        proj.write(path, PROJECT_DOCS[args.name][2])
        print(path)
    elif args.action == "list":
        for name in PROJECT_DOCS:
            status, _ = doc_status(proj, name)
            print("\t".join([name, status, proj.doc_path(name)]))
    else:
        failed = False
        for name in PROJECT_DOCS:
            status, issues = doc_status(proj, name)
            if status == "draft":
                failed = True
                for issue in issues:
                    print(f"{proj.doc_path(name)}: {issue}")
            else:
                print(f"{name}: {status}")
        return 1 if failed else 0


# --- commands ------------------------------------------------------------------------------


SECTION_HEADER = "<!-- sdd:start -->"
SECTION_FOOTER = "<!-- sdd:end -->"


def tooling_url(vcs):
    """Where this CLI and the skills come from, so a repo's agent file can point readers there."""
    url = vcs.for_path(HERE).remote_url(REMOTE)
    if not url:
        return None
    m = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?$", url)
    if m:
        url = f"https://{m.group(1)}/{m.group(2)}"
    return url.removesuffix(".git")


def format_section(url, path, host_lines=()):
    hosting = "".join(f"{line}\n" for line in host_lines)
    origin = f"installed from {url} (`ai-workflow/install.sh`)" if url else "installed by the `ai-workflow` tooling (`install.sh`)"
    return (
        f"{SECTION_HEADER}\n"
        f"## Task workflow\n\n"
        f"This project tracks architecture decisions, business rules and tasks with the `sdd` CLI. The CLI and the agent skills it relies on "
        f"(`sdd-planning`, `sdd-claim-task`, `sdd-review-task`, `sdd-orchestrate`) are {origin}.\n\n"
        f"sdd: {path}\n{hosting}\n"
        f"When planning a feature, use the `sdd-planning` skill. When working on or claiming a task, use the `sdd-claim-task` skill. When reviewing a task's PR, use the `sdd-review-task` skill. When orchestrating tasks with sub-agents, use the `sdd-orchestrate` skill. "
        f"To write or revise the project's goal or principles docs, use the `sdd-setup-task-workflow` skill. "
        f"An idea to plan later rather than now is recorded with `sdd idea <slug> --title \"...\" --areas <area>... [--after <task>...]`, "
        f"filling in its Idea and Context sections so it stands alone; planning sessions pick it up from there. "
        f"Code whose shape follows from an ADR or a business rule cites it in a comment (`adr: <name>`, `rule: <name>`).\n\n"
        f"`{path}/goal.md` and `{path}/principles.md`, when present, say what the project is for and the rules every change must respect: read them before planning or reviewing, and treat them as the context every task belongs to. "
        f"`sdd checks --task <slug>` prints the project-specific review checks of the records and specs a task links.\n"
        f"{SECTION_FOOTER}\n"
    )


def hosting_lines(content, args=None):
    """The `sdd-host:`, `sdd-merge:`, `sdd-models:`, `sdd-review-areas:` and `sdd-push-dropped:` lines of the section: what
    `sdd init`'s flags say, else what it has now."""
    given = {k: getattr(args, k, None) for k in ("host", "merge_method", "auto_merge", "review_area", "push_dropped")}
    current = PUSH_DROPPED_RE.search(content)
    push_dropped = given["push_dropped"] or (parse_push_dropped(current.group(1)) if current else None)
    current = REVIEW_AREAS_RE.search(content)
    review_areas = parse_review_areas(current.group(1)) if current else []
    if given["review_area"]:
        review_areas = [] if given["review_area"] == ["none"] else given["review_area"]
    current = MODELS_RE.search(content)
    models = parse_models(current.group(1)) if current else {}
    for slot in MODEL_SLOTS:
        model = getattr(args, f"model_{slot}", None)
        if model == "none":
            models.pop(slot, None)
        elif model:
            models[slot] = model
    name, merge = HOST_RE.search(content), MERGE_RE.search(content)
    name = given["host"] or (name.group(1) if name else None)
    method, flags = (merge.group(1), merge.group(2).split()) if merge else (None, [])
    method = given["merge_method"] or method
    auto = given["auto_merge"] == "yes" if given["auto_merge"] else "auto" in flags
    lines = [f"sdd-host: {name}"] if name else []
    if method or auto:
        lines.append(f"sdd-merge: {method or 'squash'}{' auto' if auto else ''}")
    if models:
        lines.append("sdd-models: " + " ".join(f"{s}={models[s]}" for s in MODEL_SLOTS if s in models))
    if review_areas:
        lines.append("sdd-review-areas: " + " ".join(review_areas))
    if push_dropped:
        lines.append(f"sdd-push-dropped: {push_dropped}")
    return lines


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


def cmd_root(args):
    proj = open_project(args)
    print(f"{proj.root}\nmode: {proj.mode}")


def cmd_stale(args):
    """Fails when the data root's checkout isn't what main has, so planning doesn't start from a stale view."""
    proj = open_project(args)
    if proj.mode == "local":
        print("local mode: nothing to sync")
        return
    repo, rel = proj.repo, proj.rel
    base = default_branch(repo)
    repo.fetch(REMOTE, base, retry=False)
    if args.fix:
        sync_with_main(repo, base, rel)
    behind = repo.rev_list_count(f"HEAD..{REMOTE}/{base}", rel)
    dirty = repo.status_porcelain(rel).strip()
    problems = []
    if behind:
        problems.append(f"behind {REMOTE}/{base} by {behind} commits touching {rel}: pull first")
    if dirty:
        problems.append(f"uncommitted changes under {rel}:\n{dirty}")
    if problems:
        print("\n".join(problems))
        return 1
    print(f"up to date with {REMOTE}/{base}")


def open_slugs(repo, rev, rel):
    files = repo.list_files(*(f"{rel}/tasks/{s}/" for s in OPEN_STATES), rev=rev)
    return {os.path.basename(p)[:-3] for p in files if p.endswith(".md")}


def text_at(repo, rev, path):
    """A file's text in a commit; empty when the commit doesn't have it."""
    try:
        return repo.read_file(path, rev=rev)
    except FileNotFoundError:
        return ""


def marker_at(repo, rev):
    for name in AGENT_FILES:
        m = MARKER_RE.search(text_at(repo, rev, name))
        if m:
            return m.group(1)
    return None


def cmd_changes(args):
    """What a range of commits changed, so a project can tell which of its checks to run again: `code` when a file
    outside the data root and the `--docs` paths changed, or the `sdd:` line that tells code where the data is;
    `tasks` when only those changed but a task left the open states, for checks that read which tasks are open;
    `docs` otherwise. Markdown isn't docs by default: code may read it as a prompt or a template."""
    repo = args.ctx.code_repo()
    old, _, new = args.range.partition("..")
    if new.startswith("."):
        raise Error("give a range as A..B (the commits B has that A doesn't diff from A itself, not from a merge base)")
    old, new = old or "HEAD", new or "HEAD"
    for rev in (old, new):
        repo.rev_parse(f"{rev}^{{commit}}")
    proj = open_project(args)
    root, top = os.path.realpath(proj.root), os.path.realpath(repo.path)
    rel = os.path.relpath(root, top) if root.startswith(top + os.sep) else None
    excludes = [f":(exclude){p}" for p in ([rel] if rel else []) + args.docs]
    code = repo.diff_names(old, new, ".", *excludes, quoted=True)
    if marker_at(repo, old) != marker_at(repo, new):
        code.append("the `sdd:` line in " + " or ".join(AGENT_FILES))
    gone = sorted(open_slugs(repo, old, rel) - open_slugs(repo, new, rel)) if rel else []
    kind, items = ("code", code) if code else ("tasks", gone) if gone else ("docs", [])
    print("\n  ".join([kind, *items]))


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


def cmd_records(args):
    proj = open_project(args)
    records = proj.records(args.kind)
    if getattr(args, "amended", False):
        marked = lambda names: ",".join(n + (" (proposed)" if records[n].meta.get("status") == "proposed" else "") for n in names)
        for name, own, shared, linked in consolidation_candidates(records, proj.tasks()):
            if not args.area or area_matches(args.area, records[name].meta.get("areas") or []):
                print("\t".join([name, str(len(own) + len(shared)), str(linked), marked(own), marked(shared)]))
        return
    refs = record_refs(records, args.kind, proj.tasks(), proj.specs())
    for name, a in sorted(records.items(), key=lambda kv: (-refs[kv[0]], kv[0])):
        if args.area and not area_matches(args.area, a.meta.get("areas") or []):
            continue
        if not args.all and a.meta.get("status") not in LIVE_STATUSES:
            continue
        print("\t".join([name, a.meta.get("status", ""), str(refs[name]), ",".join(a.meta.get("areas") or []), a.meta.get("title", "")]))


def cmd_areas(args):
    proj = open_project(args)
    counts = {}
    for items in (*(proj.records(kind).values() for kind in KINDS), proj.specs().values(), proj.tasks().values()):
        for item in items:
            for area in item.meta.get("areas") or []:
                counts[area] = counts.get(area, 0) + 1
    for area, n in sorted(counts.items()):
        print(f"{n}\t{area}")


def citations(vcs, paths, skip=None):
    """(prefix, name, file, line) for each `adr: <name>` or `rule: <name>` in the text files under `paths`, leaving out
    binaries, what git ignores, and `skip` (the data root, whose files mention records by design)."""
    out = []
    for path in paths:
        if not vcs.exists(path):
            raise Error(f"no such file or directory: {path}")
        top = os.path.normpath(os.path.join(vcs.path, path))
        repo = try_toplevel(vcs.for_path(top if vcs.is_dir(top) else os.path.dirname(top)))
        hits = grep_citations(vcs.for_path(repo), top, skip) if repo else walk_citations(top, skip)
        for path, lineno, text in hits:
            out += [(m.group(1), m.group(2), path, lineno) for m in CITE_RE.finditer(text)]
    return out


def grep_citations(repo, top, skip):
    # One `git grep` instead of reading every file: it skips binaries (-I) and ignored files, and stays fast on
    # large repos. The pattern is a coarse ERE that works on any platform's regex engine; CITE_RE filters exactly.
    spec = [os.path.relpath(top, repo.path)]
    if skip and not os.path.relpath(skip, repo.path).startswith(".."):
        spec.append(f":(exclude){os.path.relpath(skip, repo.path)}")
    return [(os.path.join(repo.path, path), lineno, line)
            for path, lineno, line in repo.grep(r"(adr|rule):[[:space:]]*[0-9]{4}-[0-9]{2}-[0-9]{2}-", *spec)]


def walk_citations(top, skip):
    """Outside a repo: every non-hidden text file under `top`."""
    files = [top] if os.path.isfile(top) else []
    for d, dirs, names in os.walk(top):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        files += [os.path.join(d, n) for n in names]
    hits = []
    for path in files:
        if skip and os.path.abspath(path).startswith(skip + os.sep):
            continue
        try:
            if os.path.getsize(path) > CITE_MAX_BYTES:
                continue
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        hits += [(path, i, line) for i, line in enumerate(data.decode(errors="ignore").splitlines(), 1)]
    return hits


def cmd_context(args):
    """A reading list for planning: foundations, the ADRs, business rules and specs matching the areas, words or the
    code that cites them, and the work, questions and ideas around them. Business rules bind features in any area,
    so the others are listed too while there are few."""
    snapshot = open_project(args).snapshot()
    tasks, specs, questions, ideas = snapshot.tasks, snapshot.specs, snapshot.questions, snapshot.ideas
    adrs, rules = snapshot.records_of(ADR), snapshot.records_of(RULE)
    refs = {**record_refs(adrs, ADR, tasks, specs), **record_refs(rules, RULE, tasks, specs)}
    words = [w.lower() for w in args.grep]
    cited = {(prefix, name) for prefix, name, _, _ in citations(args.ctx.vcs, args.path)}
    in_code = {name for prefix, name in cited if name in {ADR.cite: adrs, RULE.cite: rules}[prefix]}

    def matches(path, meta):
        if args.area and area_matches(args.area, meta.get("areas") or []):
            return True
        if words:
            text = snapshot.files.read(path).lower()
            return any(w in text for w in words)
        return False

    threshold = max(3, len(tasks) // 3)
    foundations = [n for n in adrs if refs[n] >= threshold]
    matched = [n for n, a in adrs.items() if n not in foundations and (n in in_code or matches(a.path, a.meta))]
    live_rules = {n: r for n, r in rules.items() if r.meta.get("status") in LIVE_STATUSES}
    # A superseded rule still cited by the code is listed too: the code may still enforce the old rule.
    matched_rules = [n for n, r in rules.items() if n in in_code or (n in live_rules and matches(r.path, r.meta))]
    matched_specs = [n for n, s in specs.items() if matches(s.path, s.meta)]
    if not args.area and not words and not args.path:
        print("no --area, --grep or --path given: showing only the foundations and business rules (`sdd areas` lists the areas in use)")

    def line(n, r):
        note = "".join(f" ({k} {', '.join(r.meta[k])})" for k in ("superseded-by", "amended-by") if r.meta.get(k))
        note += " (cited in the code)" if n in in_code else ""
        return f"  {n}\t{r.meta.get('status', '')}\t{refs[n]} refs\t{r.meta.get('title', '')}{note}"

    print(f"foundations (ADRs referenced by at least {threshold} tasks or specs):")
    for n in sorted(foundations, key=lambda n: -refs[n]):
        print(line(n, adrs[n]))
    print("matching ADRs:")
    for n in sorted(matched, key=lambda n: (adrs[n].meta.get("status") != "accepted", -refs[n], n)):
        print(line(n, adrs[n]))
    print("matching business rules:")
    for n in matched_rules:
        print(line(n, rules[n]))
    others = [n for n in live_rules if n not in matched_rules]
    print("other business rules (a feature in any area may have to respect them):")
    if len(live_rules) <= RULES_LISTED:
        for n in others:
            print(line(n, rules[n]))
    elif others:
        counts = {}
        for n in others:
            for area in rules[n].meta.get("areas") or ["(no area)"]:
                counts[area] = counts.get(area, 0) + 1
        print(f"  {len(others)} more, by area (`sdd rules --area <area>`): " + ", ".join(f"{a} {c}" for a, c in sorted(counts.items())))
    print("matching specs:")
    for n in matched_specs:
        print(f"  {n}\t{specs[n].meta.get('title', '')}")
    unknown = sorted(f"{prefix}: {name}" for prefix, name in cited if name not in in_code)
    if unknown:
        print("cited in the code but unknown (renamed or never written?): " + ", ".join(unknown))
    relevant = set(foundations if not matched else []) | set(matched) | set(matched_rules)
    print("tasks referencing the matching ADRs, business rules or specs:")
    for slug, t in sorted(tasks.items(), key=lambda kv: (kv[1].state != "done", kv[0])):
        if relevant & set(linked_records(t.meta)) or set(matched_specs) & set(task_specs(t.meta)):
            print(f"  {slug}\t{t.state}\t{t.meta.get('title', '')}")
    print("questions on them (answered ones may carry requirements):")
    for slug, q in sorted(questions.items(), key=lambda kv: (kv[1].state != "open", kv[0])):
        if relevant & set(linked_records(q.meta)):
            print(f"  {slug}\t{q.state}\t{q.meta.get('title', '')}")
    print("ideas in these areas or on them (closed ones were planned or dropped already):")
    for slug, i in sorted(ideas.items(), key=lambda kv: (kv[1].state != "open", kv[0])):
        if relevant & set(linked_records(i.meta)) or matches(i.path, i.meta):
            print(f"  {slug}\t{idea_state(i, tasks)}\t{i.meta.get('title', '')}")


def cmd_checks(args):
    """Project-specific review checks: the `## Review checks` of ADRs, business rules and specs in the given areas, or of
    those a task's brief reads (plus the given areas, if any)."""
    print_checks(Loaded(open_project(args).snapshot()), args.area, args.task)


def print_checks(data, wanted_areas, task):
    records, specs = data.records, data.specs
    areas, linked = list(wanted_areas), set()
    if task:
        t = find_task(data.tasks, task)
        # What the brief reads, not everything in its records' areas: a record's areas are far wider than one change,
        # and most of their checks wouldn't apply. Not `uses:`: a task that only relies on a component isn't reviewed
        # against it.
        linked = {name for name, _ in in_force(records, linked_records(t.meta))} | set(t.meta.get("spec") or [])
    live = {n: a for n, a in records.items() if a.meta.get("status") in LIVE_STATUSES}
    for name, item in sorted(list(live.items()) + list(specs.items())):
        if (areas or task) and name not in linked and not area_matches(areas, item.meta.get("areas") or []):
            continue
        bullets = data.review_checks(item.path)
        if not bullets:
            continue
        print(f"{name}\t{','.join(item.meta.get('areas') or [])}\t{item.meta.get('title', '')}")
        for b in bullets:
            print("  " + b.replace("\n", "\n  "))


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


def cmd_list(args):
    proj = open_project(args)
    rows = []
    for slug, t in proj.tasks().items():
        if args.state and t.state != args.state:
            continue
        if args.json:
            rows.append({"slug": slug, "state": t.state, "date": t.date, "title": t.meta.get("title", ""), "claimed": t.meta.get("claimed", ""),
                         **{k: t.meta.get(k) or [] for k in ("areas", "after", "spec", "uses", "needs")}, "worker": t.meta.get("worker", ""),
                         "user_review": t.meta.get("user-review", "")})
            continue
        print("\t".join([slug, t.state if not t.date else f"done/{t.date}", t.meta.get("title", ""), t.meta.get("claimed", "")]))
    if args.json:
        print(json.dumps(rows))


def cmd_ready(args):
    snapshot = open_project(args).snapshot()
    tasks, questions, records, g = snapshot.tasks, snapshot.questions, snapshot.records, snapshot.graph
    ready = [s for s, t in tasks.items() if t.state in STARTABLE and not not_ready(g, s, tasks, questions, records)]
    cycle = g.find_cycle()
    if cycle and args.target is not None:
        raise Error("dependency cycle: " + " -> ".join(cycle))
    if cycle:
        # Unrelated work can still go ahead, but nothing would otherwise say why these never show up.
        print(f"dependency cycle: {' -> '.join(cycle)} (these tasks can never start; fix with `sdd dep rm`)", file=sys.stderr)
    result = {"cycle": cycle or None}
    if args.target is not None:
        ready, behind, chain, closure, stuck = toward(g, tasks, questions, records, ready, args.target)
        result.update(target=args.target, done=tasks[args.target].state == "done", closure=sorted(closure), stuck=stuck)
        order = lambda s: (-chain[s], -behind[s], s)
    else:
        # The tasks waiting behind each one, transitively, so whoever picks the next task can
        # start the one that frees the most work.
        behind = {s: len(downstream(g, [s])) - 1 for s in ready}
        order = lambda s: (-behind[s], s)
    rows = []
    for slug in sorted(ready, key=order):
        t = tasks[slug]
        row = [slug, t.state, t.meta.get("title", ""), str(behind[slug]), ",".join(t.meta.get("needs") or []), t.meta.get("worker", ""),
               t.meta.get("user-review", "")]
        rows.append({"slug": slug, "state": t.state, "title": t.meta.get("title", ""), "behind": behind[slug], "needs": t.meta.get("needs") or [],
                     "worker": t.meta.get("worker", ""), "user_review": t.meta.get("user-review", ""),
                     **({"chain": chain[slug]} if args.target is not None else {})})
        if not args.json:
            print("\t".join(row + ([str(chain[slug])] if args.target is not None else [])))
    if args.json:
        print(json.dumps({**result, "ready": rows}))


def toward(g, tasks, questions, records, ready, target):
    """The ready tasks the target still waits on, with the work waiting behind each on the way to
    it and the unfinished tasks on its longest chain to it, target included.

    All of the target's unfinished prerequisites must be done before it starts, so the order that
    gets there soonest starts the longest chain first. Prints to stderr what the closure waits on
    that finishing ready tasks won't free: open questions, proposed records, `needs`, work already in
    progress, unknown prerequisites, and returns them too, with the closure. Assumes the graph has no cycle."""
    t = find_task(tasks, target)
    if t.state == "done":
        print(f"{target} is already done", file=sys.stderr)
        return [], {}, {}, set(), {}
    closure, stack = set(), [target]
    while stack:
        s = stack.pop()
        if s not in closure and s in tasks and tasks[s].state != "done":
            closure.add(s)
            stack.extend(g.prereqs(s))
    chain = {}

    def length(s):
        if s not in chain:
            chain[s] = 1 if s == target else 1 + max(length(d) for d in g.dependents(s) if d in closure)
        return chain[s]

    ready = [s for s in ready if s in closure]
    behind = {s: len(downstream(g, [s]) & closure) - 1 for s in ready}
    for s in ready:
        length(s)
    stuck, held = [], {}
    for s in sorted(closure):
        reasons = ([f"question {q}" for q in open_blockers(questions, s)] + [f"proposed {r}" for r in unaccepted(records, tasks[s].meta)]
                   + [f"needs {n}" for n in tasks[s].meta.get("needs") or []]
                   + [f"unknown prerequisite {p}" for p in g.prereqs(s) if p not in tasks])
        if tasks[s].state == "in-progress":
            reasons.append("in-progress")
        if reasons:
            held[s] = reasons
        if reasons and s == target:
            print(f"{target} itself: {', '.join(reasons)}", file=sys.stderr)
        elif reasons:
            stuck.append(f"{s} ({', '.join(reasons)})")
    if stuck:
        print(f"{target} also waits on: " + "; ".join(stuck), file=sys.stderr)
    return ready, behind, chain, closure, held


def cmd_show(args):
    print_show(Loaded(open_project(args).snapshot()), args.slug)


def linked_questions(questions, slug):
    return [(s, q) for s, q in sorted(questions.items()) if slug in (q.meta.get("tasks") or []) or slug in (q.meta.get("blocks") or [])]


def print_show(data, slug):
    tasks, questions, g = data.tasks, data.questions, data.graph
    t = find_task(tasks, slug)
    print(f"slug: {slug}\nstate: {t.state}\ntitle: {t.meta.get('title', '')}\nfile: {t.path}")
    print(f"areas: {', '.join(t.meta.get('areas') or [])}".rstrip())
    if t.meta.get("claimed"):
        print(f"claimed: {t.meta['claimed']}")
    if t.meta.get("needs"):
        print(f"needs: {', '.join(t.meta['needs'])}")
    if t.meta.get("user-review"):
        print(f"user review: {t.meta['user-review']}")
    for key in ("worker", "escalated"):
        if t.meta.get(key):
            print(f"{key}: {t.meta[key]}")
    state_of = lambda s: tasks[s].state if s in tasks else "missing"
    print("prereqs:" + "".join(f"\n  {p}\t{state_of(p)}" for p in g.prereqs(slug)))
    print("dependents:" + "".join(f"\n  {d}\t{state_of(d)}" for d in g.dependents(slug)))
    records, specs = data.records, data.specs
    for kind in KINDS:
        print(f"{kind.link}:" + "".join(f"\n  {records[a].path if a in records and records[a].kind is kind else a + ' (missing)'}"
                                        for a in t.meta.get(kind.link) or []))
    print("specs:" + "".join(f"\n  {specs[s].path if s in specs else s + ' (missing)'}" for s in t.meta.get("spec") or []))
    if t.meta.get("uses"):
        print("uses:" + "".join(f"\n  {specs[s].path if s in specs else s + ' (missing)'}" for s in t.meta["uses"]))
    related = linked_questions(questions, slug)
    print("questions:" + "".join(f"\n  {s}\t{q.state}{' (blocks this task)' if slug in (q.meta.get('blocks') or []) else ''}\t{q.path}" for s, q in related))
    if t.state in STARTABLE:
        blockers = not_ready(g, slug, tasks, questions, records)
        print("ready: " + ("yes" if not blockers else "no, waiting on " + ", ".join(blockers)))


def summary(text, drop):
    """A record without its `drop` sections, and the names of those it had. Review checks are left out too:
    `sdd brief` prints them in its review checks section."""
    kept, omitted = [], []
    for i, part in enumerate(re.split(r"^(?=## )", text, flags=re.M)):
        name = part.split("\n", 1)[0][3:].strip()
        if i and name in drop:
            omitted.append(name)
        elif not i or name != CHECKS_SECTION:
            kept.append(part)
    return "".join(kept), omitted


def printed(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(*args)
    return out.getvalue().rstrip()


def spec_summary(text):
    """A spec's `## Summary` section, or without one the text between its frontmatter and its first section."""
    m = FRONTMATTER_RE.match(text)
    parts = re.split(r"^(?=## )", text[m.end():] if m else text, flags=re.M)
    return next((p for p in parts[1:] if p.split("\n", 1)[0][3:].strip() == "Summary"), parts[0]).strip()


def render(data, path, form, full):
    """(text, title suffix, bytes) of a file as `sdd brief` prints it: whole, without the `form` sections, or with
    `form` "summary" as a spec's summary. Rendered once per form for all the briefs built from `data`."""
    key = (path, form, full)
    if key not in data.rendered:
        text, suffix = data.files.read(path).rstrip(), ""
        if form == "summary" and not full:
            text, suffix = spec_summary(text), " (summary only: --full)"
        elif form and form != "summary" and not full:
            text, omitted = summary(text, form)
            text = text.rstrip()
            suffix = f" (without {', '.join(omitted)}: --full)" if omitted else ""
        data.rendered[key] = (text, suffix, len(text.encode()))
    return data.rendered[key]


def brief_parts(data, slug, review=False, full=False):
    """The parts of `sdd brief <slug>` as (title, text, bytes, doc): doc is (kind, name) for an ADR, rule or spec,
    for `sdd cost`. Each linked ADR or rule is followed by the records that changed it since."""
    tasks, questions, specs, records = data.tasks, data.questions, data.specs, data.records
    t = find_task(tasks, slug)
    status = printed(print_show, data, slug)
    parts = [("status (sdd show)", status, len(status.encode()), None)]
    # (label, path or missing name, what to drop unless --full, (status, pointer), doc): a superseded or retired
    # record is only a pointer.
    files = [("task", t.path, (), None, None)]
    for name, via in in_force(records, linked_records(t.meta)):
        r = records.get(name)
        if r is None:
            files.append((next(k.label for k in KINDS if name in (t.meta.get(k.link) or [])), name, (), None, None))
            continue
        label, doc = r.kind.label + (f", {via[0]} {via[1]}" if via else ""), (r.kind.name, name)
        successors = r.meta.get("superseded-by") or []
        if r.meta.get("status") == "superseded" and successors:
            files.append((label, r.path, (), ("superseded", f"Superseded by {', '.join(successors)}: read that instead."), doc))
        elif r.meta.get("status") == "superseded":
            files.append((label, r.path, (), ("superseded", "Superseded, with no successor: no longer in force."), doc))
        elif r.meta.get("status") == "retired":
            files.append((label, r.path, (), ("retired", f"Retired: {retired_as(r.meta)}."), doc))
        else:
            files.append((label, r.path, ADR_FULL_ONLY if r.kind is ADR else (), None, doc))
    whole = t.meta.get("spec") or []
    for x in task_specs(t.meta):
        files.append(("spec" if x in whole else "spec (uses)", specs[x].path if x in specs else x, () if x in whole else "summary", None,
                      ("spec", x) if x in specs else None))
    files += [(f"question ({q.state})", q.path, ANSWERED_FULL_ONLY if q.state == "answered" else (), None, None)
              for _, q in linked_questions(questions, slug)]
    # The worker reads them too, so that what it builds leaves room for them before the reviewer checks it does.
    files += [("dependent task", tasks[d].path, DEPENDENT_FULL_ONLY, None, None) for d in data.graph.dependents(slug)]
    if review:
        docs = [(name, data.files.doc_path(name)) for name in PROJECT_DOCS]
        files += [(name, path, (), None, None) for name, path in docs if data.files.has(path)]
    for kind, path, form, pointer, doc in files:
        if not os.path.isabs(path):
            parts.append((f"{kind}: {path} (missing)", "", 0, None))
            continue
        title = f"{kind}: {os.path.relpath(path, data.files.root)}"
        if pointer:
            parts.append((f"{title} ({pointer[0]})", pointer[1], len(pointer[1].encode()), doc))
            continue
        text, suffix, size = render(data, path, form, full)
        parts.append((title + suffix, text, size, doc))
    checks = printed(print_checks, data, [], slug)
    parts.append(("review checks (sdd checks --task)", checks, len(checks.encode()), None))
    return parts


def pr_part(title, text):
    return (title, text, len(text.encode()), None)


def fix_parts(ctx, slug):
    """The PR's description and the latest review, for the worker that fixes it: the review must be of the checked-out commit."""
    repo = ctx.code_repo()
    host = ctx.host(repo.path)
    number = find_pr(host, slug)
    description = host.pr_body(number)
    reviews = [m for m in pr_markers(host, number) if m.kind == "sdd-review"]
    if not reviews:
        raise Error(f"PR #{number} has no sdd-review comment to fix")
    latest = reviews[-1]
    head, commit = repo.rev_parse("HEAD"), marker_field(latest, "commit")
    if not (head.startswith(commit) or commit.startswith(head)):
        raise Error(f"the latest review (comment {latest.id}) is of commit {commit}, but HEAD is {head}: "
                    "check out the commit it reviewed, or wait for the review of this one")
    return [pr_part(f"PR #{number} description", description.rstrip()), pr_part(f"latest review: comment {latest.id}", latest.body.rstrip())]


def rereview_parts(ctx, slug):
    """The earlier reviews and decisions on the PR, and the commits the fixes made. A review of a branch with no PR
    yet, or with the host out of reach, is the first one: it only says so on stderr."""
    try:
        host = ctx.host(ctx.code_repo().path)
        markers = pr_markers(host, find_pr(host, slug))
        fixes = fixes_range(markers)
    except Error as e:
        print(f"sdd: no earlier reviews read: {e}", file=sys.stderr)
        return []
    parts = [pr_part(f"{m.kind} comment {m.id}", m.body.rstrip()) for m in markers]
    return parts + ([pr_part("fixes since the last review (git diff range)", fixes)] if fixes else [])


def cmd_brief(args):
    """Prints a task and everything linked to it, review checks included so a worker keeps them from the start:
    what `working.md` asks a worker to read, and with `--review` what `reviewing.md` asks a reviewer to read, in
    one output instead of a dozen reads. A table of contents with sizes comes first, ADRs, specs the task only uses
    and answered questions are cut to what binds the work unless `--full`, and a brief too long for a tool to print
    in full goes to a file. `--fix` adds the PR's description and the latest review, and `--review` the earlier reviews
    and decisions and the commits the fixes made, all in the same output."""
    parts = brief_parts(Loaded(open_project(args).snapshot()), args.slug, args.review, args.full)
    if args.fix:
        parts += fix_parts(args.ctx, args.slug)
    elif args.review:
        parts += rereview_parts(args.ctx, args.slug)
    toc = "contents (bytes):\n" + "".join(f"  {size:>6}  {title}\n" for title, _, size, _ in parts)
    brief = toc + "".join(f"\n=== {title}\n\n{text}\n" for title, text, _, _ in parts)
    if len(brief) <= BRIEF_MAX:
        print(brief, end="")
        return
    fd, path = tempfile.mkstemp(prefix=f"sdd-brief-{args.slug}-", suffix=".md")
    with os.fdopen(fd, "w") as f:
        f.write(brief)
    print(f"{toc}\nThe brief is {len(brief.encode())} bytes, too long to print in full: read it from {path}")


def brief_costs(data):
    """The brief size of each live task, and the bytes each ADR, rule and spec adds to each brief that loads it:
    ({slug: bytes}, {(kind, name): [bytes per task]})."""
    sizes, docs = {}, {}
    for slug, t in data.tasks.items():
        if t.state == "done":
            continue
        parts = brief_parts(data, slug)
        sizes[slug] = sum(size for _, _, size, _ in parts)
        for _, _, size, doc in parts:
            if doc:
                docs.setdefault(doc, []).append(size)
    return sizes, docs


def cmd_cost(args):
    """What the docs cost to read: each ADR, rule and spec by the bytes it adds to the live tasks' briefs, summed
    over the tasks that load it, after a line on how long those briefs are."""
    data = Loaded(open_project(args).snapshot())
    sizes, docs = brief_costs(data)
    if not sizes:
        print("0 live tasks")
        return
    values = sorted(sizes.values())
    largest = max(sizes, key=lambda s: (sizes[s], s))
    print(f"{len(sizes)} live tasks, brief bytes: median {int(statistics.median(values))}, "
          f"90th percentile {values[-(-9 * len(values) // 10) - 1]}, largest {sizes[largest]} ({largest})")
    rows = []
    for (kind, name), loads in docs.items():
        item = data.specs[name] if kind == "spec" else data.records[name]
        if not args.area or area_matches(args.area, item.meta.get("areas") or []):
            rows.append((sum(loads), max(loads), len(loads), kind, name))
    for row in sorted(rows, key=lambda r: (-r[0], r[4]))[:args.top]:
        print("\t".join(map(str, row)))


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


def cmd_questions(args):
    proj = open_project(args)
    questions = proj.questions()

    def priority(item):
        # Open first; among them, the ones holding back the most work, then the oldest.
        slug, q = item
        return (q.state != "open", -len(q.meta.get("blocks") or []), -len(q.meta.get("tasks") or []), q.meta.get("asked", ""), slug)

    all_tasks, rows = proj.tasks(), []
    since = questions_added_since(proj, args.since) if args.since else None
    for slug, q in sorted(questions.items(), key=priority):
        tasks, blocks = q.meta.get("tasks") or [], q.meta.get("blocks") or []
        if (q.state != "open" or deferred(q, all_tasks)) and not args.all:
            continue
        if since is not None and slug not in since:
            continue
        if args.stale and not stale_question(q, all_tasks):
            continue
        if args.task and args.task not in tasks and args.task not in blocks:
            continue
        if args.arch and args.arch not in (q.meta.get(ADR.link) or []):
            continue
        if args.rule and args.rule not in (q.meta.get(RULE.link) or []):
            continue
        state = f"deferred until {','.join(q.meta['revisit'])}" if deferred(q, all_tasks) else q.state
        if args.json:
            rows.append({"slug": slug, "state": q.state, "deferred": bool(deferred(q, all_tasks)), "title": q.meta.get("title", ""),
                         "tasks": tasks, "blocks": blocks, "asked": q.meta.get("asked", "")})
            continue
        print("\t".join([slug, state, q.meta.get("title", ""), ",".join(tasks), ",".join(blocks), q.meta.get("asked", "")]))
    if args.json:
        print(json.dumps(rows))


def questions_added_since(proj, rev):
    """Slugs of the questions whose file was added after `rev`, so a run can report what it raised."""
    if proj.mode == "local":
        raise Error("local mode: the data isn't in git, --since has no history to read")
    try:
        added = proj.repo.diff_names(rev, "HEAD", os.path.relpath(proj.questions_dir, proj.repo.path), added=True, renames=True)
    except VcsError as e:
        raise Error(f"git diff {rev}..HEAD failed:\n{e.detail}") from None
    return {os.path.basename(p)[:-3] for p in added if p.endswith(".md")}


def blockers(snapshot):
    """Open questions holding up work right now: each blocks a startable task whose prerequisites
    are all done, so the answer is the only thing in the way. Ranked by how much work waits behind
    the tasks it blocks (them plus their transitive dependents), then oldest first."""
    tasks, questions, g = snapshot.tasks, snapshot.questions, snapshot.graph
    open_count = sum(1 for q in questions.values() if q.state == "open" and not deferred(q, tasks))

    rows = []
    for slug, q in questions.items():
        if q.state != "open" or deferred(q, tasks):
            continue
        # An in-progress task blocked by a question is work already built, held for the answer.
        waiting = sorted(s for s in q.meta.get("blocks") or []
                         if s in tasks and (tasks[s].state == "in-progress" or tasks[s].state in STARTABLE and not unmet(g, s, tasks)))
        if waiting:
            rows.append({"slug": slug, "title": q.meta.get("title", ""), "blocks": waiting,
                         "held": [s for s in waiting if tasks[s].state == "in-progress"],
                         "downstream": len(downstream(g, waiting)), "asked": q.meta.get("asked", "")})
    rows.sort(key=lambda r: (-r["downstream"], r["asked"], r["slug"]))
    return {"open": open_count, "blockers": rows}


def on_main(proj, fn):
    """Runs `fn(Project)` on the data root as the remote main branch has it, in a throwaway
    worktree, so a session sees what everyone else merged rather than a checkout that may be
    behind. Local-mode data isn't in git: `fn` runs on the working copy."""
    if proj.mode == "local":
        return fn(proj)
    with throwaway_worktree(proj.repo, latest_main(proj.repo)) as worktree:
        return fn(project_in(proj, worktree))


def latest_main(repo):
    """The remote main branch, fetched if the remote is within reach."""
    base = default_branch(repo)
    with contextlib.suppress(VcsError):
        repo.fetch(REMOTE, base, retry=False)
    return f"{REMOTE}/{base}"


def cmd_blockers(args, files=None):
    result = blockers((files or open_project(args)).snapshot())  # `--main` is handled in run_command()
    if args.json:
        print(json.dumps(result))
        return
    if not result["blockers"]:
        print(f"no question alone blocks a task ({result['open']} open)")
        return
    print(f"open: {result['open']}")
    for r in result["blockers"]:
        blocks = ",".join(s + (" (in-progress)" if s in r["held"] else "") for s in r["blocks"])
        print("\t".join([r["slug"], r["title"], blocks, str(r["downstream"]), r["asked"]]))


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


def cmd_ideas(args):
    proj = open_project(args)
    tasks = proj.tasks()
    rows = []
    for slug, i in proj.ideas().items():
        if i.state != "open" and not args.all:
            continue
        if args.ready and (i.state != "open" or idea_waiting(i, tasks)):
            continue
        if args.area and not area_matches(args.area, i.meta.get("areas") or []):
            continue
        rows.append((i.state != "open", bool(idea_waiting(i, tasks)), i.meta.get("raised", ""), slug, i))
    for *_, slug, i in sorted(rows, key=lambda r: r[:4]):
        print("\t".join([slug, idea_state(i, tasks), i.meta.get("title", ""), ",".join(i.meta.get("areas") or []), i.meta.get("raised", "")]))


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


def check_review_checks(files, path):
    """A reviewer reads checks from many files at once: each must be one bullet it can tick, and few enough to read."""
    bullets, prose = review_checks(files, path)
    out = []
    if prose:
        out.append(f"{path}: `## {CHECKS_SECTION}` has lines that aren't bullets; each check is one `- ` item a reviewer can verify")
    if len(bullets) > CHECKS_MAX:
        out.append(f"{path}: over {CHECKS_MAX} review checks; keep the ones a reviewer can't infer from the decision itself")
    return out


def accumulations(vcs, files, tasks, questions, records, specs):
    """What grows with every plan and lengthens what each worker and reviewer reads, and broken links."""
    out = []
    adrs = {n: r for n, r in records.items() if r.kind is ADR}
    for name, own, shared, linked in consolidation_candidates(adrs, tasks):
        if len(own) + len(shared) > AMENDMENTS_MAX:
            out.append(f"{name} has {len(own) + len(shared)} amendments, linked by {linked} live tasks: restate it in one record "
                       "(maintenance.md; `sdd adrs --amended`)")
    stale = sum(1 for q in questions.values() if stale_question(q, tasks))
    if stale:
        out.append(f"{stale} open questions link only done tasks: close them (answering.md, \"Stale questions\"; `sdd questions --stale`)")
    checked = [(item.meta.get("areas") or [], len(review_checks(files, item.path)[0]))
               for item in [*(r for r in records.values() if r.meta.get("status") in LIVE_STATUSES), *specs.values()]]
    for area in sorted({a for areas, _ in checked for a in areas}):
        counts = [n for areas, n in checked if n and area_matches([area], areas)]
        if sum(counts) > CHECKS_AREA_MAX:
            out.append(f"area {area} collects {sum(counts)} review checks from {len(counts)} records: retire the ones a test or lint "
                       f"enforces (maintenance.md; `sdd checks --area {area}`)")
    for path in files.markdown():
        top = os.path.dirname(path)
        broken = [t for t, p in link_targets(files.read(path)) if p and not vcs.exists(os.path.join(top, urllib.parse.unquote(p)))]
        if broken:
            out.append(f"{path}: links that don't resolve: {', '.join(broken)}")
    return out


def records_at(proj, rev, files):
    """The text in `rev` of each record the data root has now, by its path here."""
    here = {os.path.relpath(r.path, proj.repo.path): r.path for kind in KINDS for r in files.records(kind).values()}
    # A data root reached through a symlink reads as outside its repo, which git refuses to look up.
    inside = [rel for rel in here if not rel.startswith("..")]
    return {here[rel]: text for rel, text in proj.repo.batch_read_blobs(rev, inside).items()}


def cmd_validate(args):
    ctx, proj = args.ctx, open_project(args)
    snapshot = proj.snapshot()
    files = snapshot.files
    errors, warnings = [], []
    seen, tasks = {}, {}
    for slug, state, path, date in files.task_files():
        if slug in seen:
            errors.append(f"duplicate task slug {slug}: {seen[slug]} and {path}")
        seen[slug] = path
        if not SLUG_RE.match(slug):
            errors.append(f"invalid slug: {path}")
        if date is not None and not DATE_RE.match(date):
            errors.append(f"done directory is not a YYYY-MM-DD date: {os.path.dirname(path)}")
        try:
            meta = files.meta(path)
        except Error as e:
            errors.append(str(e))
            continue
        if not meta.get("title"):
            errors.append(f"{path}: missing title")
        if "worker" in meta and meta["worker"] != "light":
            errors.append(f"{path}: worker must be `light`, got {meta['worker']!r}; leave it out for the default model")
        if "escalated" in meta and meta.get("worker") != "light":
            errors.append(f"{path}: escalated needs worker: light; only a light task is escalated")
        elif "escalated" in meta and not (meta["escalated"].isdigit() and int(meta["escalated"]) >= 1):
            errors.append(f"{path}: escalated must be the review round, a positive number, got {meta['escalated']!r}")
        if meta.get("user-review") == "":
            errors.append(f"{path}: user-review is empty; say what the user checks, or remove it with `sdd set {slug} --user-review`")
        tasks[slug] = Task(state, path, date, meta)
    for d in proj.state_dirs():
        # Projects set up before ideas existed get their directories from the next mutating command.
        if os.path.dirname(d) == proj.ideas_dir and not proj.vcs.is_dir(proj.ideas_dir):
            continue
        if not proj.vcs.is_file(os.path.join(d, ".gitkeep")):
            errors.append(f"missing {os.path.relpath(d, proj.root)}/.gitkeep (any mutating `sdd` command recreates it)")
    g = Graph.from_tasks(tasks)
    for slug, t in sorted(tasks.items()):
        for p in t.meta.get("after") or []:
            if p == slug:
                errors.append(f"self-dependency: {slug}")
            elif p not in tasks:
                errors.append(f"{t.path}: unknown prerequisite {p}")
    cycle = g.find_cycle()
    if cycle:
        errors.append("dependency cycle: " + " -> ".join(cycle))
    specs, records = files.specs(), {}
    base_ref, on_main = None, {}
    if proj.mode == "shared" and try_toplevel(proj.vcs):
        base_ref = f"{REMOTE}/{default_branch(proj.repo)}"
        if proj.repo.rev_parse(base_ref, check=False):
            on_main = records_at(proj, base_ref, files)
    for kind in KINDS:
        of_kind = files.records(kind)
        for name, a in of_kind.items():
            if name in records:
                errors.append(f"{a.path}: same name as {records[name].path}; names are unique across ADRs and business rules")
            records[name] = a
            if not RECORD_RE.match(name + ".md"):
                errors.append(f"{kind.label} name is not YYYY-MM-DD-<slug>.md: {a.path}")
            if a.legacy:
                warnings.append(f"{a.path}: no frontmatter")
                continue
            status = a.meta.get("status", "")
            if status not in RECORD_STATUSES:
                errors.append(f"{a.path}: status must be one of {', '.join(RECORD_STATUSES)}, got {status!r}")
            if not a.meta.get("areas"):
                warnings.append(f"{a.path}: no areas, so `sdd context` can't find it by area")
            warnings += spaced_areas(a.path, name, a.meta)
            for key in ("supersedes", "amends", "superseded-by", "amended-by"):
                for ref in a.meta.get(key) or []:
                    if ref not in of_kind:
                        errors.append(f"{a.path}: unknown {kind.label} {ref} in {key}")
            if status == "retired":
                for x in a.meta.get("into") or []:
                    if x not in specs:
                        warnings.append(f"{a.path}: retired into spec {x}, which no longer exists; point `into:` at the spec that describes the detail now")
            text, body = files.read(a.path), files.sections(a.path)
            if kind is ADR:
                # Once accepted the body changes only with the user's agreement, so the warning would stay on every long
                # record already agreed. The same goes for an Intent, which older records don't have.
                if status == "proposed" and len(text.splitlines()) > ADR_MAX_LINES:
                    warnings.append(f"{a.path}: over {ADR_MAX_LINES} lines; an ADR records a decision, a description of how things are belongs in a spec (`sdd spec`)")
                if status == "proposed" and not body.get("Intent"):
                    warnings.append(f"{a.path}: empty or missing `## Intent`; say in a line or two what the decision is for, so a case it doesn't cover is settled from it")
                if status != "proposed" and not body.get("Alternatives considered"):
                    warnings.append(f"{a.path}: no alternatives considered; a decision with no alternatives reads as a spec, or wasn't one")
            else:
                if not body.get("Rule"):
                    (warnings if status == "proposed" else errors).append(f"{a.path}: empty `## Rule` section; the rule is what later changes must keep")
                if status == "proposed" and not body.get("Questions it answers"):
                    warnings.append(f"{a.path}: empty or missing `## Questions it answers`; a rule earns its place by the cases it settles without asking anyone")
            warnings += check_review_checks(files, a.path)
            if status != "proposed" and a.path in on_main:
                old = on_main[a.path]
                old_meta = parse_frontmatter(old)
                if old_meta is not None and old_meta.get("status") != "proposed" and frozen_wording(old) != frozen_wording(text):
                    warnings.append(f"{a.path}: body changed since {base_ref}; changing an accepted {kind.label} is the user's call, so they agree to it before it merges")

    def check_records(path, meta, history=False):
        # A record deleted with `sdd retire --delete` is unlinked from live files only: history keeps its name.
        for kind in KINDS:
            for a in meta.get(kind.link) or []:
                if (a not in records and not history) or (a in records and records[a].kind is not kind):
                    errors.append(f"{path}: unknown {kind.label} {a}")

    used = {x for t in tasks.values() if t.state != "done" for x in t.meta.get("uses") or []}
    for name, s in specs.items():
        if not SLUG_RE.match(name):
            errors.append(f"invalid spec slug: {s.path}")
        if not s.meta.get("title"):
            errors.append(f"{s.path}: missing title")
        if not s.meta.get("areas"):
            warnings.append(f"{s.path}: no areas, so `sdd context` can't find it by area")
        warnings += spaced_areas(s.path, name, s.meta)
        check_records(s.path, s.meta)
        body = files.sections(s.path)
        linking = [t for t in tasks.values() if name in task_specs(t.meta)]
        if name in used and not body.get("Summary"):
            warnings.append(f"{s.path}: live tasks use it (`uses:`) but it has no `## Summary`, which is all `sdd brief` prints for them; "
                            "say in a few lines what the component is for and what others may rely on")
        if len(body.get("Summary", "").splitlines()) > SUMMARY_MAX_LINES:
            warnings.append(f"{s.path}: `## Summary` over {SUMMARY_MAX_LINES} lines; it is what tasks that only use the component read")
        if ("Goal" in body or "How it works" in body) and linking and all(t.state == "done" for t in linking):
            warnings.append(f"{s.path}: a feature spec whose tasks are all done; move what lasts to component specs, ADRs and rules, "
                            "then delete it (maintenance.md)")
        for name in ("Goal", "How it works"):
            if name in body and not body[name]:
                warnings.append(f"{s.path}: empty `## {name}` section; a feature spec is what workers settle open details from")
        warnings += check_review_checks(files, s.path)
    for slug, t in sorted(tasks.items()):
        warnings += spaced_areas(t.path, slug, t.meta)
        check_records(t.path, t.meta, t.state == "done")
        for s in task_specs(t.meta):
            # A feature spec is deleted once its last task is done: done tasks keep naming it as history.
            if s not in specs and t.state != "done":
                errors.append(f"{t.path}: unknown spec {s}")
        if t.state in ("in-progress", "done"):
            blockers = [p for p in unmet(g, slug, tasks) if p in tasks]
            if blockers:
                warnings.append(f"{slug} is {t.state} but prerequisites aren't done: {', '.join(blockers)}")
    seen, questions = {}, {}
    for slug, state, path in files.question_files():
        if slug in seen:
            errors.append(f"duplicate question slug {slug}: {seen[slug]} and {path}")
        seen[slug] = path
        if not SLUG_RE.match(slug):
            errors.append(f"invalid slug: {path}")
        try:
            meta = files.meta(path)
        except Error as e:
            errors.append(str(e))
            continue
        questions[slug] = Question(state, path, meta)
        body = files.sections(path)
        # A question is read long after the conversation that raised it, so it must stand alone.
        for name in ("Question", "Context"):
            if not body.get(name):
                errors.append(f"{path}: empty `## {name}` section")
        if state == "answered" and not body.get("Answer"):
            errors.append(f"{path}: answered without an `## Answer`")
        if state == "open" and body.get("Answer"):
            warnings.append(f"{path}: has an answer but is still open (run `sdd answer {slug}`)")
        for key in ("tasks", "blocks", "revisit"):
            for s in meta.get(key) or []:
                if s not in tasks:
                    errors.append(f"{path}: unknown task {s} in {key}")
        check_records(path, meta, state == "answered")
        if not meta.get("title"):
            errors.append(f"{path}: missing title")
        if not (meta.get("tasks") or linked_records(meta)):
            warnings.append(f"{path}: links to no task, architecture decision or business rule, so nobody will find it from there")
    # An in-progress task blocked by a question is held for a decision (`working.md`), not an error.
    for slug, t in sorted(tasks.items()):
        if t.state == "done":
            blocking = open_blockers(questions, slug)
            if blocking:
                warnings.append(f"{slug} is done but blocked by open questions: {', '.join(blocking)}")
    seen, ideas = {}, {}
    for slug, state, path in files.idea_files():
        if slug in seen:
            errors.append(f"duplicate idea slug {slug}: {seen[slug]} and {path}")
        seen[slug] = path
        if not SLUG_RE.match(slug):
            errors.append(f"invalid slug: {path}")
        try:
            meta = files.meta(path)
        except Error as e:
            errors.append(str(e))
            continue
        ideas[slug] = Idea(state, path, meta)
        body = files.sections(path)
        # Planned weeks later by someone who wasn't there: a bare title can't be designed from.
        for name in ("Idea", "Context"):
            if not body.get(name):
                errors.append(f"{path}: empty `## {name}` section")
        if state == "closed" and not body.get("Outcome"):
            errors.append(f"{path}: closed without an `## Outcome`")
        if not meta.get("title"):
            errors.append(f"{path}: missing title")
        for key in ("after", "tasks"):
            for s in meta.get(key) or []:
                if s not in tasks:
                    errors.append(f"{path}: unknown task {s} in {key}")
        check_records(path, meta, state == "closed")
        for x in meta.get("into") or []:
            # `close-idea` checked each name existed, and a feature spec is deleted once its tasks are done: a closed
            # idea's `into` is history. A deleted spec can't be told from other names that are gone, so none are errors.
            if x not in tasks and x not in records and x not in specs and state != "closed":
                errors.append(f"{path}: unknown task, architecture decision, business rule or spec {x} in into")
        if state == "open" and not meta.get("areas"):
            warnings.append(f"{path}: no areas, so `sdd context` won't show it when planning in its areas")
    warnings += accumulations(proj.vcs, files, tasks, questions, records, specs)
    data = Loaded(snapshot)
    data.tasks, data.questions, data.specs, data.records = tasks, questions, specs, records
    try:
        sizes, _ = brief_costs(data)
    except Error as e:
        sizes = {}
        warnings.append(f"can't compute the median brief size: {e}")
    if sizes and statistics.median(sizes.values()) > BRIEF_MAX / 2:
        warnings.append(f"the median brief of the {len(sizes)} live tasks is {int(statistics.median(sizes.values()))} bytes, over half of "
                        f"the {BRIEF_MAX} a tool prints in full: `sdd cost` shows the docs that cost the most to read (maintenance.md)")
    if proj.mode == "shared" and not args.dir:
        # Code cites records by name, so a renamed one or one that changed leaves comments pointing at the past.
        # Warnings, not errors: code written before the workflow may cite informally.
        repo = ctx.code_repo()
        for prefix, name, path, lineno in citations(ctx.vcs, [repo.path], skip=proj.root):
            r, where = records.get(name), f"{os.path.relpath(path, ctx.vcs.path)}:{lineno}"
            if not r:
                warnings.append(f"{where}: cites {prefix}: {name}, which doesn't exist")
            elif r.kind.cite != prefix:
                warnings.append(f"{where}: cites {prefix}: {name}, which is a {r.kind.label}; cite it as `{r.kind.cite}: {name}`")
            elif r.meta.get("status") == "superseded":
                warnings.append(f"{where}: cites {prefix}: {name}, superseded by {', '.join(r.meta.get('superseded-by') or [])}")
            elif r.meta.get("status") == "retired":
                warnings.append(f"{where}: cites {prefix}: {name}, retired: {retired_as(r.meta)}")
        # The section in the agent file is a copy of this CLI's template, so repos fall behind upgrades.
        marker, marker_file = read_marker(repo)
        if marker_file:
            m = re.search(rf"{re.escape(SECTION_HEADER)}.*?{re.escape(SECTION_FOOTER)}\n?", repo.read_file(marker_file), re.S)
            if m and m.group(0) != format_section(tooling_url(ctx.vcs), marker, hosting_lines(m.group(0))):
                warnings.append(f"{marker_file}: the task workflow section is from an older version (run `sdd init` to refresh it)")
    for name in PROJECT_DOCS:
        status, issues = doc_status(files, name)
        if status == "missing":
            warnings.append(f"no {PROJECT_DOCS[name][0]}: planning sessions won't know the project's {name} (`sdd doc new {name}`)")
        for issue in issues:
            errors.append(f"{proj.doc_path(name)}: {issue}")
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    if not errors:
        open_q = sum(1 for q in questions.values() if q.state == "open")
        open_i = sum(1 for i in ideas.values() if i.state == "open")
        n_adrs = sum(1 for r in records.values() if r.kind is ADR)
        print(f"ok: {len(tasks)} tasks, {len(g.edges)} dependencies, {n_adrs} architecture decisions, {len(records) - n_adrs} business rules, "
              f"{open_q} open questions, {open_i} open ideas")
    return 1 if errors else 0


def cmd_render(args):
    proj = open_project(args)
    tasks = proj.tasks()
    g = Graph.from_tasks(tasks)
    styles = {
        "todo": "",
        "tech-debt": ' style=dashed',
        "bug": ' color="#c0392b"',
        "in-progress": ' style=filled fillcolor="#ffe08a"',
        "done": ' style=filled fillcolor="#d9d9d9" fontcolor="#666666"',
    }
    hidden = {s for s, t in tasks.items() if t.state == "done"} if args.hide_done else set()
    print("digraph tasks {\n  rankdir=LR;\n  node [shape=box];")
    for n in sorted(g.nodes - hidden):
        state = tasks[n].state if n in tasks else "missing"
        print(f'  "{n}" [label="{n}\\n({state})"{styles.get(state, " color=red")}];')
    for a, b in sorted(g.edges):
        if a not in hidden and b not in hidden:
            print(f'  "{a}" -> "{b}";')
    print("}")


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
        sync_with_main(repo, base, rel)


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


def cmd_escalations(args):
    """How often a light task had to be redone on the default model, from the done tasks."""
    light = [(slug, t) for slug, t in open_project(args).tasks().items() if t.state == "done" and t.meta.get("worker") == "light"]
    escalated = [(slug, t) for slug, t in light if t.meta.get("escalated")]
    print(f"light: {len(light)} done, {len(escalated)} escalated ({int(100 * len(escalated) / len(light) + 0.5) if light else 0}%)")
    for slug, t in escalated:
        print("\t".join([slug, t.meta["escalated"], t.meta.get("title", "")]))


def cmd_round(args):
    """What the orchestrator does next on a task's PR, from the review and decisions markers alone."""
    proj = open_project(args)
    t = proj.get(args.slug)
    repo = args.ctx.code_repo()
    host = args.ctx.host(repo.path)
    number = args.pr if args.pr is not None else find_pr(host, args.slug)
    markers = pr_markers(host, number)
    for m in markers:
        if m.kind == "sdd-review":
            review_counts(m)
        marker_round(m)
    step = {"round": 1, "next": "review", "agent": "fresh"}
    last = markers[-1] if markers else None
    if last is not None:
        rnd = marker_round(last)
        review = last if last.kind == "sdd-review" else decided_review(markers, last)
        critical, high, medium, low = review_counts(review)
        above = critical + high + medium
        if last.kind == "sdd-decisions":
            # A fix whose finding came in the prompt (a failed check, a held question's answer) changed what no review has seen.
            unreviewed = not above and last.fields.get("source") != "prompt" and (not low or small_final_fix(repo, review, last))
            if unreviewed:
                step = {"round": rnd, "next": "approve"}
                if low:
                    step["unreviewed"] = fixes_range(markers)
            elif low and not above and rnd > ROUND_CAP and last.fields.get("source") != "prompt":
                # Lows alone always get their final fix, but past the cap one that can't land unreviewed would start another round.
                step = {"round": rnd, "next": "stop"}
            else:
                step = {"round": rnd + 1, "next": "review", "agent": "fresh"}
        elif above:
            # The cap hands a PR that doesn't converge to the user; the user's own review is them taking it back.
            fixing = rnd <= ROUND_CAP or last.fields.get("source") == "user"
            step = {"round": rnd, "next": "fix", "agent": "fresh"} if fixing else {"round": rnd, "next": "stop"}
        elif low:
            step = {"round": rnd, "next": "final-fix", "agent": "resume"}
        else:
            step = {"round": rnd, "next": "approve"}
    if step["next"] in ("review", "fix"):
        step["model"] = "stronger" if step["round"] >= STRONGER_FROM else "default"
    if step["next"] == "fix" and t.meta.get("worker") == "light" and not t.meta.get("escalated"):
        step["escalate"] = step["round"]
    if markers:
        step["reviews"] = " ".join(str(m.id) for m in markers if m.kind == "sdd-review")
        step["decisions"] = " ".join(str(m.id) for m in markers if m.kind == "sdd-decisions")
        step["range"] = fixes_range(markers) if step["next"] == "review" else None
    reviews = [m for m in markers if m.kind == "sdd-review"]
    if step["next"] == "approve" and markers:
        step["commit"] = marker_field(markers[-1], "commit")  # what was reviewed or decided: a later push is neither
    if step["next"] == "approve" and reviews[-1].fields.get("risk") in RISKS:
        step["risk"] = reviews[-1].fields["risk"]
    if step["next"] == "approve" and "areas" in reviews[-1].fields:
        # A re-review reports the areas of its fix range only, so the PR's are those of all its reviews.
        areas = set()
        for m in (m for m in reviews if "areas" in m.fields):
            raw = m.fields["areas"]
            names = raw.split(",") if raw else []
            # A space cuts the list at it and leaves a token without a key: a shorter list would read as a diff outside those areas.
            stray = [t for t in MARKER_LINE_RE.match(m.body.split("\n", 1)[0].strip()).group(2).split() if "=" not in t]
            if stray or "" in names:
                raise Error(f"comment {m.id}: the sdd-review marker's areas={' '.join([raw, *stray])} must be <area>,<area> without spaces or empty names")
            areas.update(names)
        step["areas"] = sorted(areas)
    installed = os.path.normpath(os.path.join(HERE, "..", "..", "docs", "sdd", "dispatch.md"))
    step["rules"] = installed if os.path.isfile(installed) else "dispatch.md"
    if args.json:
        print(json.dumps({"pr": number, **{k: v for k, v in step.items() if v not in (None, "")}}))
        return
    order = ("round", "next", "agent", "model", "escalate", "risk", "areas", "reviews", "decisions", "range", "unreviewed", "commit", "rules")
    print(f"pr: {number}")
    for key in order:
        if step.get(key) not in (None, ""):
            value = ",".join(step[key]) if key == "areas" else step[key]
            print(f"{key}: {value}".rstrip())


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


READ_ONLY = (cmd_ready, cmd_show, cmd_brief, cmd_cost, cmd_list, cmd_context, cmd_checks, cmd_records, cmd_areas,
             cmd_questions, cmd_blockers, cmd_ideas, cmd_validate, cmd_render, cmd_doc, cmd_round, cmd_escalations)


def run_command(args):
    if not getattr(args, "main", False):
        return args.fn(args)
    # `--main` runs a read-only command against a throwaway worktree of the remote main branch, so a
    # session can see what everyone merged without syncing its own checkout first.
    if args.fn not in READ_ONLY or (args.fn is cmd_doc and args.action == "new"):
        raise Error("--main is for read-only commands (ready, show, brief, list, context, checks, questions, blockers, validate, ...)")
    proj = open_project(args)
    if proj.mode == "local":
        raise Error("local mode: the data isn't shared, there is no main to read")
    if args.fn is cmd_blockers:
        return cmd_blockers(args, RevProject(proj, latest_main(proj.repo), dirs=("tasks", "questions")))

    def on_main_root(p):
        args.dir = p.root
        return args.fn(args)

    return on_main(proj, on_main_root)


@functools.lru_cache(maxsize=None)
def build_parser():
    """Built once per process: it takes longer than most commands `invoke()` runs. Every parse shares the `default=[]`
    lists, so a command never changes one of its arguments in place."""
    p = argparse.ArgumentParser(prog="sdd", description=__doc__.split("\n")[0])
    p.add_argument("--dir", metavar="PATH", help="use the data root at PATH instead of the repo's configuration")
    p.add_argument("--main", action="store_true", help="read the data as the remote main branch has it, not this checkout (shared mode, read-only commands)")
    sub = p.add_subparsers(dest="cmd", required=True)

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

    s = sub.add_parser("config", help="the settings the repo's agent-file section records: host, merge method, auto-merge, models, review areas "
                       "and what runs push of a dropped task's work")
    s.add_argument("--json", action="store_true", help="print {host, merge_method, auto_merge, models, review_areas, push_dropped}")
    s.set_defaults(fn=cmd_config)

    s = sub.add_parser("root", help="print the data root and mode; fails if the project isn't initialized")
    s.set_defaults(fn=cmd_root)

    s = sub.add_parser("stale", help="fetch and fail if the data root is behind main or has uncommitted changes (run before planning)")
    s.add_argument("--fix", action="store_true", help="first drop uncommitted changes that already match main and fast-forward; changes that differ are kept")
    s.set_defaults(fn=cmd_stale)

    s = sub.add_parser("changes", help="what a range of commits changed, to tell which checks to run again: code (with the files), tasks (only the data root and --docs paths, "
                       "but tasks left todo, tech-debt, bug or in-progress: finished, deleted or renamed) or docs")
    s.add_argument("range", help="A..B, or A for A..HEAD: e.g. <commit the checks ran on>..HEAD, or $(git merge-base origin/main HEAD)..origin/main")
    s.add_argument("--docs", nargs="+", action="extend", default=[], metavar="PATHSPEC",
                   help="paths outside the data root that no check reads, as git pathspecs from the repo root (README.md '*/README.md'); "
                        "never Markdown that code reads, such as a prompt or a template")
    s.set_defaults(fn=cmd_changes)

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

    s = sub.add_parser("adrs", help="list architecture decisions by how many tasks and specs reference them: name, status, refs, areas, title")
    s.add_argument("--area", nargs="+", action="extend", metavar="AREA", help="only ADRs in these areas (prefix match)")
    s.add_argument("--amended", action="store_true", help="the accepted ADRs to restate in place, most amended first: name, amendments, live tasks linking them, "
                   "its own amendments (the restated ADR supersedes them), the shared ones (they also amend other ADRs and stay in force)")
    s.set_defaults(fn=cmd_records, kind=ADR, all=True)

    s = sub.add_parser("rules", help="list the business rules in force (proposed or accepted) by how many tasks and specs reference them: name, status, refs, areas, title")
    s.add_argument("--area", nargs="+", action="extend", metavar="AREA", help="only rules in these areas (prefix match)")
    s.add_argument("--all", action="store_true", help="include superseded, retired and deprecated rules")
    s.set_defaults(fn=cmd_records, kind=RULE)

    s = sub.add_parser("spec", help="create a living spec in specs/: how something is, kept current by the PRs that change it")
    s.add_argument("slug")
    s.add_argument("--title", required=True)
    s.add_argument("--areas", nargs="+", action="extend", default=[], metavar="AREA")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR", help="the decisions behind it")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE", help="the business rules it introduces or respects")
    s.add_argument("--feature", action="store_true", help="a planned feature's description: Goal, How it works and Shape sections")
    s.set_defaults(fn=cmd_spec)

    s = sub.add_parser("areas", help="list the areas in use by ADRs, business rules, specs and tasks in any state, with counts")
    s.set_defaults(fn=cmd_areas)

    s = sub.add_parser("context", help="reading list for planning: foundation ADRs, ADRs, business rules and specs matching areas, keywords or cited in code, the other business rules, and the tasks, questions and ideas on them")
    s.add_argument("--area", nargs="+", action="extend", default=[], metavar="AREA", help="areas the feature touches (prefix match)")
    s.add_argument("--grep", nargs="+", action="extend", default=[], metavar="WORD", help="words to look for in ADR, business rule and spec files")
    s.add_argument("--path", nargs="+", action="extend", default=[], metavar="PATH", help="code files or directories the feature touches: the ADRs and business rules their `adr:`/`rule:` comments cite")
    s.set_defaults(fn=cmd_context)

    s = sub.add_parser("checks", help="review checks from the `## Review checks` of ADRs, business rules and specs: all, or those in some areas or of a task")
    s.add_argument("--area", nargs="+", action="extend", default=[], metavar="AREA", help="areas the change touches (prefix match); with --task, added to the task's checks")
    s.add_argument("--task", metavar="SLUG", help="a task: the checks of the ADRs, business rules and specs its brief reads (`arch:`, `rules:` and `spec:`, "
                   "with the amendments and successors read with them), not of everything in their areas")
    s.set_defaults(fn=cmd_checks)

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

    s = sub.add_parser("list", help="list tasks: slug, state, title, claim")
    s.add_argument("state", nargs="?", choices=[*OPEN_STATES, "done"])
    s.add_argument("--json", action="store_true", help="print [{slug, state, date, title, claimed, after, spec, uses, needs, worker, user_review}]")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("ready", help="list todo/tech-debt/bug tasks whose prerequisites are all done: slug, state, title, tasks waiting behind it, needs, worker (light or empty), "
                       "user review (what the user checks in its PR, or empty)")
    s.add_argument("--for", dest="target", metavar="SLUG", help="only SLUG and the ones it waits on, longest chain to SLUG first; adds that chain's length as a last column, counts only the work waiting on the way to SLUG, and prints to stderr what else holds it up")
    s.add_argument("--json", action="store_true", help="print {cycle, ready: [{slug, state, title, behind, needs, worker, user_review, chain}]}, with --for also target, done, "
                   "closure (the unfinished tasks it waits on, itself included) and stuck ({slug: [what holds it up]})")
    s.set_defaults(fn=cmd_ready)

    s = sub.add_parser("show", help="show a task's state, file, dependencies, architecture decisions and business rules")
    s.add_argument("slug")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("brief", help="print a task with its ADRs and rules (each followed by its amendments and successors), specs, questions and review checks, after a table of contents; --review adds goal, principles and dependents; to a file when too long to print")
    s.add_argument("slug")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--review", action="store_true", help="what a reviewer reads: also the project docs and the dependents' task files, and when the PR has earlier "
                   "reviews or decisions, their comments and the commit range of the fixes (needs `gh`)")
    g.add_argument("--fix", action="store_true", help="what a fix worker reads: also the PR's description and the latest review comment; fails unless that review is of HEAD (needs `gh`)")
    s.add_argument("--full", action="store_true", help="print ADRs whole, not only their Intent and Decision: also " + ", ".join(ADR_FULL_ONLY)
                   + "; the specs it uses whole, not only their summary; and answered questions whole, not only their Answer")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("round", help="what to do next on a task's PR, from its sdd-review and sdd-decisions comments: pr, round, next (review, fix, final-fix, approve, stop), "
                       "agent, model, escalate, risk, areas, reviews, decisions, range, unreviewed (the final fix's commits that land without a re-review), "
                       "commit (at approve, the commit the last review or decisions cover: the one to merge), "
                       "rules (needs `gh`)")
    s.add_argument("slug")
    s.add_argument("--pr", type=int, metavar="NUMBER", help="the PR, instead of the open one whose head branch is the slug")
    s.add_argument("--json", action="store_true", help="print the same fields as one object; at approve, risk is the last review's and areas the ones all the PR's reviews named, "
                   "left out when the last one has no areas=")
    s.set_defaults(fn=cmd_round)

    s = sub.add_parser("escalate", help="record that a light task's review found more than lows in a round, so its fix went to the default model: sets `escalated`, uncommitted")
    s.add_argument("slug")
    s.add_argument("--round", type=int, required=True, metavar="N", help="the review's round")
    s.set_defaults(fn=cmd_escalate)

    s = sub.add_parser("escalations", help="how many done light tasks were escalated, then those: slug, round, title")
    s.set_defaults(fn=cmd_escalations)

    s = sub.add_parser("cost", help="what the docs cost to read: the live tasks' brief sizes, then each ADR, business rule and spec they load "
                       "by its bytes times the tasks loading it: product, bytes, tasks, kind, name")
    s.add_argument("--area", nargs="+", action="extend", default=[], metavar="AREA", help="only docs in these areas (prefix match)")
    s.add_argument("--top", type=int, default=15, metavar="N", help="how many docs to list (default 15)")
    s.set_defaults(fn=cmd_cost)

    s = sub.add_parser("doc", help="project docs (goal, principles): new writes the template, list shows their status, check fails on drafts")
    s.add_argument("action", choices=["new", "list", "check"])
    s.add_argument("name", nargs="?", choices=list(PROJECT_DOCS))
    s.add_argument("--force", action="store_true", help="with new: overwrite an existing doc")
    s.set_defaults(fn=cmd_doc)

    s = sub.add_parser("ask", help="record an open question, linked to the tasks and ADRs it concerns")
    s.add_argument("slug")
    s.add_argument("--title", required=True)
    s.add_argument("--task", nargs="+", action="extend", default=[], metavar="TASK", help="tasks the question came up in or concerns")
    s.add_argument("--arch", nargs="+", action="extend", default=[], metavar="ADR", help="architecture decisions it touches (file name without .md)")
    s.add_argument("--rule", nargs="+", action="extend", default=[], metavar="RULE", help="business rules it touches (file name without .md)")
    s.add_argument("--blocks", nargs="+", action="extend", default=[], metavar="TASK", help="tasks that can't start until it's answered")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("questions", help="list open questions by priority (most blocked tasks, most linked tasks, oldest): slug, state, title, tasks, blocked tasks, asked")
    s.add_argument("--task", metavar="SLUG", help="only questions linked to or blocking this task")
    s.add_argument("--arch", metavar="ADR", help="only questions touching this architecture decision")
    s.add_argument("--rule", metavar="RULE", help="only questions touching this business rule")
    s.add_argument("--all", action="store_true", help="include answered questions")
    s.add_argument("--since", metavar="REV", help="only questions added since this commit (shared mode)")
    s.add_argument("--stale", action="store_true", help="only open questions whose linked tasks are all done: to close (answering.md, \"Stale questions\")")
    s.add_argument("--json", action="store_true", help="print [{slug, state, deferred, title, tasks, blocks, asked}]")
    s.set_defaults(fn=cmd_questions)

    s = sub.add_parser("blockers", help="open questions that are the only thing holding up a task: slug, title, blocked tasks, work waiting behind them, asked")
    s.add_argument("--json", action="store_true", help="print {open, blockers: [{slug, title, blocks, held, downstream, asked}]}; held are the blocked tasks already in progress")
    s.add_argument("--main", action="store_true", dest="main", help="same as the global --main, kept for callers that pass it here")
    s.set_defaults(fn=cmd_blockers)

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

    s = sub.add_parser("ideas", help="list open ideas, ready to plan first, then oldest: slug, state (ready, waiting on <tasks>, closed), title, areas, raised")
    s.add_argument("--ready", action="store_true", help="only the open ideas whose prerequisites are done")
    s.add_argument("--area", nargs="+", action="extend", default=[], metavar="AREA", help="only ideas in these areas (prefix match)")
    s.add_argument("--all", action="store_true", help="include closed ideas")
    s.set_defaults(fn=cmd_ideas)

    s = sub.add_parser("close-idea", help="close an idea once its `## Outcome` says what planning made of it (planned, or dropped and why)")
    s.add_argument("slug")
    s.add_argument("--into", nargs="+", action="extend", default=[], metavar="ITEM", help="the tasks, ADRs, business rules and specs it was planned into")
    s.set_defaults(fn=cmd_close_idea)

    s = sub.add_parser("validate", help="check task, question and idea files: frontmatter, dependencies form a DAG, references exist")
    s.set_defaults(fn=cmd_validate)

    s = sub.add_parser("render", help="print the dependency graph as styled DOT (pipe to `dot -Tsvg`)")
    s.add_argument("--hide-done", action="store_true")
    s.set_defaults(fn=cmd_render)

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
    args.ctx = ctx
    try:
        return run_command(args) or 0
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
