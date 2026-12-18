"""The task data: its files, as the working tree or a commit has them, the models read from them, and the queries over those."""
import dataclasses
import functools
import os
import re
from collections import namedtuple
from types import MappingProxyType
from typing import Mapping

from .errors import Error

MARKER_RE = re.compile(r"^sdd:\s*(\S+)\s*$", re.M)
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RECORD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$")
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)
OPEN_STATES = ("todo", "in-progress", "tech-debt", "bug")
STARTABLE = ("todo", "tech-debt", "bug")
QUESTION_STATES = ("open", "answered")
IDEA_STATES = ("open", "closed")
RECORD_STATUSES = ("proposed", "accepted", "superseded", "retired", "deprecated")
LIVE_STATUSES = ("proposed", "accepted")
ADR_MAX_LINES = 100
CHECKS_SECTION = "Review checks"
CHECKS_MAX = 10
# Past these `sdd validate` points at maintenance.md: every worker and reviewer reads what they count.
CHECKS_AREA_MAX = 20
AMENDMENTS_MAX = 1
# What `sdd brief` leaves out of an ADR unless `--full`: the Intent and Decision bind the work, the reasoning around them rarely does.
ADR_FULL_ONLY = ("Context", "Alternatives considered", "Consequences")
# Likewise for an answered question: the Question and Context were for whoever answered it.
ANSWERED_FULL_ONLY = ("Question", "Context")
# And for a dependent task: what it will need from this one is in its Goal and criteria, how it plans to build them isn't.
DEPENDENT_FULL_ONLY = ("Notes",)
# Inline markdown links; a target with a scheme, an anchor or an absolute path isn't a file next to the record.
LINK_RE = re.compile(r"(\]\()([^)\s]+)")
# What closes an inline link after its target: `)`, optionally after a title.
LINK_END_RE = re.compile(r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)""")
NOT_RELATIVE_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*:|#|/)")
FENCE_RE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.S | re.M)
CODE_SPAN_RE = re.compile(r"(`+)[^\n]*?\1")
# Claude Code's Bash tool truncates output past about 30,000 characters; an agent then needs another turn to read it all.
BRIEF_MAX = 28_000
SUMMARY_MAX_LINES = 15
AGENT_FILES = ("AGENTS.md", "CLAUDE.md")
LIST_KEYS = ("after", "arch", "rules", "spec", "uses", "needs", "tasks", "blocks", "revisit", "areas", "supersedes", "amends", "superseded-by", "amended-by", "into")
LEGACY_STATUS_RE = re.compile(r"^- Status:\s*(.+?)\s*$", re.M)
LEGACY_DATE_RE = re.compile(r"^- Date:\s*(\S+)\s*$", re.M)
LOCAL_KEY = "sdd.root"
REMOTE = "origin"
TASK_TEMPLATE = """\
---
title: {title}
areas: [{areas}]
after: [{after}]
arch: [{arch}]
rules: [{rules}]
---

## Goal

## Acceptance criteria

## Notes
"""
ADR_TEMPLATE = """\
---
title: {title}
status: proposed
date: {date}
areas: [{areas}]
supersedes: [{supersedes}]
amends: [{amends}]
---

# {title}

## Intent

## Context

## Decision

## Alternatives considered

## Consequences
"""
RULE_TEMPLATE = """\
---
title: {title}
status: proposed
date: {date}
areas: [{areas}]
supersedes: [{supersedes}]
amends: [{amends}]
---

# {title}

## Rule

## Why

## Questions it answers
"""
SPEC_TEMPLATE = """\
---
title: {title}
areas: [{areas}]
arch: [{arch}]
rules: [{rules}]
---

# {title}
"""
# A component spec opens with what a task that only relies on the component reads (`uses:`), so it can skip the rest.
COMPONENT_SPEC_SECTIONS = """
## Summary
"""
# The planning session's agreed proposal: the target its tasks are implemented and reviewed against until the last
# one is done. No review checks: what must hold later lives in component specs, ADRs and business rules.
FEATURE_SPEC_SECTIONS = """
## Goal

## How it works

## Shape
"""
# Architecture decisions and business rules are the same kind of record: dated, proposed then accepted, edited in
# place once accepted only with the user's agreement, superseded by newer ones or retired into a spec, and cited from
# the code that follows them.
# They differ in what they hold and in how planning finds them: rules bind features in any area.
Kind = namedtuple("Kind", "name label dir link opt cite template")
ADR = Kind("adr", "architecture decision", "arch", "arch", "arch", "adr", ADR_TEMPLATE)
RULE = Kind("rule", "business rule", "rules", "rules", "rule", "rule", RULE_TEMPLATE)
KINDS = (ADR, RULE)
CITE_RE = re.compile(r"\b(adr|rule):\s*(\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*)")
CITE_MAX_BYTES = 2_000_000  # outside a repo only; `git grep` needs no bound
RULES_LISTED = 15
Record = namedtuple("Record", "kind path meta legacy")
Spec = namedtuple("Spec", "path meta")

QUESTION_TEMPLATE = """\
---
title: {title}
tasks: [{tasks}]
arch: [{arch}]
rules: [{rules}]
blocks: [{blocks}]
asked: {date}
---

## Question

## Context

## Answer
"""

IDEA_TEMPLATE = """\
---
title: {title}
areas: [{areas}]
after: [{after}]
tasks: [{tasks}]
arch: [{arch}]
rules: [{rules}]
raised: {date}
---

## Idea

## Context

## Outcome
"""
# Project-level docs that planning and reviews read first. Each section's comment is the brief
# the setup interview follows and `sdd doc check` fails while any of them is still in the file.
PROJECT_DOCS = {
    "goal": ("goal.md", 60, """\
# Goal

<!-- Why the project exists, not how it's built: no stack, architecture or feature list here.
Under 60 lines. A newcomer reads it once and can tell whether a proposal serves the project. -->

## Problem

<!-- What is wrong or missing today, and for whom. Two to five sentences. -->

## Users

<!-- Who it is for, one line per kind of user, and who it is explicitly not for. -->

## Goal

<!-- What the project achieves for them, as an outcome, in one or two sentences. -->

## Success

<!-- How you would know it worked: observable, measurable where possible. Three to five bullets. -->

## Non-goals

<!-- What the project deliberately won't do, so nobody plans it in. Bullets. -->

## Glossary

<!-- Domain terms with their meaning here, one line each. Only terms a newcomer would misuse. -->
"""),
    "principles": ("principles.md", 80, """\
# Principles

<!-- Principles a reviewer can check a change against: imperative, one or two lines each, with the
reason when it isn't obvious. At most about 15 in total, under 80 lines. Not here: decisions
(those are ADRs), preferences without consequences, or a restatement of the goal. Write
"None." under a section that has no rule, so it reads as decided rather than forgotten. -->

## Stack and boundaries

<!-- Languages, frameworks and services the project commits to, and what needs an ADR to add. -->

## Compatibility

<!-- What must keep working across changes: APIs, data formats, migrations, supported versions. -->

## Security and privacy

<!-- Rules for secrets, auth, personal data, and what must never leave the system. -->

## Quality

<!-- Testing expectations, performance or cost budgets, the review bar. -->

## Definition of done

<!-- What a change needs before it merges: tests, docs, migration, flags, rollout steps. -->
"""),
}
GUIDANCE_RE = re.compile(r"<!--.*?-->", re.S)

Task = namedtuple("Task", "state path date meta")
Question = namedtuple("Question", "state path meta")
Idea = namedtuple("Idea", "state path meta")


def check_slug(slug):
    if not SLUG_RE.match(slug):
        raise Error(f"invalid slug {slug!r}: use lowercase kebab-case")


# --- frontmatter ---------------------------------------------------------------------------


def parse_frontmatter(text):
    m = FRONTMATTER_RE.match(text)
    if not m:
        return None
    meta = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        # Only known list keys are parsed as lists: a title like "[WIP] fix [x]" stays a string.
        if k in LIST_KEYS:
            if not (v.startswith("[") and v.endswith("]")):
                raise Error(f"frontmatter field {k} must be a list like [a, b], got {v!r}")
            v = [x.strip() for x in v[1:-1].split(",") if x.strip()]
        meta[k] = v
    return meta


def with_meta(text, path, key, value):
    """`text`, the file at `path`, with a frontmatter field set (lists as `[a, b]`), or removed when value is None."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise Error(f"{path}: missing frontmatter")
    rendered = None if value is None else (f"[{', '.join(value)}]" if isinstance(value, list) else str(value))
    lines, done = [], False
    for line in m.group(1).splitlines():
        if line.split(":", 1)[0].strip() == key:
            if rendered is not None and not done:
                lines.append(f"{key}: {rendered}")
                done = True
            continue
        lines.append(line)
    if rendered is not None and not done:
        lines.append(f"{key}: {rendered}")
    return "---\n" + "\n".join(lines) + "\n---\n" + text[m.end():]


def split_sections(text):
    """Maps each `## heading` in the body to its text, stripped."""
    m = FRONTMATTER_RE.match(text)
    out, current = {}, None
    for line in (text[m.end():] if m else text).splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            out[current] = []
        elif current is not None:
            out[current].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


# --- graph ---------------------------------------------------------------------------------


class Graph:
    def __init__(self, nodes=(), edges=()):
        self.nodes = frozenset(nodes)
        self.edges = frozenset(edges)  # (prereq, task)

    @classmethod
    def from_tasks(cls, tasks):
        return cls(tasks, ((p, slug) for slug, t in tasks.items() for p in t.meta.get("after") or []))

    def prereqs(self, slug):
        return sorted(a for a, b in self.edges if b == slug)

    def dependents(self, slug):
        return sorted(b for a, b in self.edges if a == slug)

    def find_cycle(self):
        adj = {n: [] for n in self.nodes}
        for a, b in self.edges:
            adj.setdefault(a, []).append(b)
            adj.setdefault(b, [])
        color, stack = {}, []

        def visit(n):
            color[n] = 1
            stack.append(n)
            for m in sorted(adj[n]):
                if color.get(m) == 1:
                    return stack[stack.index(m):] + [m]
                if m not in color:
                    c = visit(m)
                    if c:
                        return c
            stack.pop()
            color[n] = 2
            return None

        for n in sorted(adj):
            if n not in color:
                c = visit(n)
                if c:
                    return c
        return None


# --- the data root -------------------------------------------------------------------------


def try_toplevel(vcs):
    try:
        return vcs.toplevel()
    except Error:
        return None


def resolve(vcs, path):
    """`path` as whoever runs sdd in `vcs.path` means it."""
    return os.path.normpath(os.path.join(vcs.path, os.path.expanduser(path)))


def read_marker(repo):
    """The `sdd:` line's path and the agent file it is in; `repo` is a `Vcs` at the repo's top level."""
    for name in AGENT_FILES:
        if repo.is_file(name):
            m = MARKER_RE.search(repo.read_file(name))
            if m:
                return m.group(1), name
    return None, None


class DataFiles:
    """What a data root holds, over whatever lists and reads its files: `files_under`, `read` and `has`. Paths are absolute."""

    DIRS = ("tasks", "questions", "ideas", "specs", ADR.dir, RULE.dir)

    def __init__(self, root, mode="shared"):
        self.root = root
        self.mode = mode
        self.tasks_dir = os.path.join(root, "tasks")
        self.questions_dir = os.path.join(root, "questions")
        self.ideas_dir = os.path.join(root, "ideas")

    def has_tasks_dir(self):
        return True

    def state_dirs(self):
        yield from (os.path.join(self.tasks_dir, s) for s in OPEN_STATES)
        yield from (os.path.join(self.questions_dir, s) for s in QUESTION_STATES)
        yield from (os.path.join(self.ideas_dir, s) for s in IDEA_STATES)

    def doc_path(self, name):
        return os.path.join(self.root, PROJECT_DOCS[name][0])

    def markdown(self):
        """The markdown files of the task data, whose links `validate` checks and `retire --delete` rewrites: the project
        docs, and everything under tasks, questions, ideas, specs, ADRs and business rules. Not the rest of a data root,
        which may be a repo's root with vendored or generated files."""
        docs = [p for p in map(self.doc_path, PROJECT_DOCS) if self.has(p)]
        return docs + [p for d in self.DIRS for p in self.files_under(os.path.join(self.root, d)) if p.endswith(".md")]

    def snapshot(self):
        """The data as it is now, read once."""
        return Snapshot(TextFiles(self.root, self.mode, {p: self.read(p) for p in self.markdown()}, self.has_tasks_dir()))

    def meta(self, path):
        meta = parse_frontmatter(self.read(path))
        if meta is None:
            raise Error(f"{path}: missing frontmatter")
        return meta

    def sections(self, path):
        return split_sections(self.read(path))

    def _named(self, *dirs, depth=1):
        """(path parts under the directory, path) of the markdown files `depth` levels into it, in order."""
        top = os.path.join(self.root, *dirs)
        found = ((p[len(top) + 1:].split(os.sep), p) for p in self.files_under(top) if p.endswith(".md"))
        return sorted((parts, p) for parts, p in found if len(parts) == depth)

    def question_files(self):
        """Yields (slug, state, path)."""
        for state in QUESTION_STATES:
            yield from ((name[:-3], state, path) for (name,), path in self._named("questions", state))

    def questions(self):
        """Maps slug -> Question. Duplicates are reported by `validate`; last one wins here."""
        return {slug: Question(state, path, self.meta(path)) for slug, state, path in self.question_files()}

    def get_question(self, slug):
        q = self.questions().get(slug)
        if not q:
            raise Error(f"unknown question: {slug}")
        return q

    def idea_files(self):
        """Yields (slug, state, path)."""
        for state in IDEA_STATES:
            yield from ((name[:-3], state, path) for (name,), path in self._named("ideas", state))

    def ideas(self):
        """Maps slug -> Idea. Duplicates are reported by `validate`; last one wins here."""
        return {slug: Idea(state, path, self.meta(path)) for slug, state, path in self.idea_files()}

    def task_files(self):
        """Yields (slug, state, path, done_date)."""
        for state in OPEN_STATES:
            yield from ((name[:-3], state, path, None) for (name,), path in self._named("tasks", state))
        yield from ((name[:-3], "done", path, date) for (date, name), path in self._named("tasks", "done", depth=2))

    def tasks(self):
        """Maps slug -> Task. Duplicates are reported by `validate`; last one wins here."""
        if not self.has_tasks_dir():
            raise Error(f"missing {self.tasks_dir} (run `sdd init`?)")
        return {slug: Task(state, path, date, self.meta(path)) for slug, state, path, date in self.task_files()}

    def get(self, slug, tasks=None):
        return find_task(tasks if tasks is not None else self.tasks(), slug)

    def records(self, kind):
        """Maps name -> Record of one kind; ADRs from before frontmatter are parsed from their heading and bullets."""
        return {name[:-3]: Record(kind, path, *record_meta(self.read(path))) for (name,), path in self._named(kind.dir)}

    def all_records(self):
        """ADRs and business rules by name: names are unique across kinds (`validate` checks)."""
        return {name: r for kind in KINDS for name, r in self.records(kind).items()}

    def specs(self):
        return {name[:-3]: Spec(path, self.meta(path)) for (name,), path in self._named("specs")}


class Project(DataFiles):
    """A data root in the working tree, the one that can be changed."""

    def __init__(self, vcs, root, mode="shared"):
        super().__init__(root, mode)
        self.vcs = vcs.for_path(root)

    @classmethod
    def open(cls, vcs, override_dir=None):
        """The project of the repo `vcs` is in, or the data root at `override_dir` (`--dir`)."""
        if override_dir:
            root = resolve(vcs, override_dir)
            if not vcs.is_dir(root):
                raise Error(f"no such directory: {root}")
            return cls(vcs, root, "shared" if try_toplevel(vcs.for_path(root)) else "local")
        repo = vcs.for_path(vcs.toplevel())
        local = repo.local_config(LOCAL_KEY)
        if local:
            return cls(vcs, resolve(repo, local), "local")
        marker, _ = read_marker(repo)
        if marker is None:
            raise Error(f"project not initialized for the task workflow (no `sdd: <path>` line in {' or '.join(AGENT_FILES)}, no `git config {LOCAL_KEY}`)")
        return cls(vcs, os.path.normpath(os.path.join(repo.path, marker)), "shared")

    @functools.cached_property
    def repo(self):
        """The repo the data is in, which may not be the code's, as a `Vcs` at its top level."""
        return self.vcs.for_path(self.vcs.toplevel())

    @property
    def rel(self):
        """The data root relative to its repo."""
        return os.path.relpath(self.root, self.repo.path)

    def has_tasks_dir(self):
        return self.vcs.is_dir(self.tasks_dir)

    def files_under(self, top):
        return self.vcs.list_files(top)

    def read(self, path):
        return self.vcs.read_file(path)

    def has(self, path):
        return self.vcs.is_file(path)

    def write(self, path, text):
        self.vcs.write_file(path, text)

    def remove(self, path):
        self.vcs.remove_file(path)

    def set_meta(self, path, key, value):
        """Sets a frontmatter field (lists as `[a, b]`), or removes it when value is None."""
        self.write(path, with_meta(self.read(path), path, key, value))

    def ensure_dirs(self):
        # Without a placeholder, moving the last file out of a state dir looks like a directory
        # rename to git, and merges then move files that other branches added there.
        for d in self.state_dirs():
            keep = os.path.join(d, ".gitkeep")
            if not self.vcs.exists(keep):
                self.write(keep, "")

    def move(self, path, dest_dir):
        self.ensure_dirs()
        dest = os.path.join(dest_dir, os.path.basename(path))
        self.vcs.move_file(path, dest)
        # `sdd done` moves a task one folder deeper (done/<date>/), which breaks the links its body was written with.
        src_dir = os.path.dirname(path)
        if src_dir != dest_dir:
            text = self.read(dest)
            moved = retarget(text, lambda target: relocated(target, src_dir, dest_dir))
            if moved != text:
                self.write(dest, moved)
        return dest


class TextFiles(DataFiles):
    """A data root already read: `texts` maps each file's path to its text, and nothing else is ever looked at."""

    def __init__(self, root, mode, texts, tasks_dir=True):
        super().__init__(root, mode)
        self.texts = MappingProxyType(texts)
        self._tasks_dir = tasks_dir

    def has_tasks_dir(self):
        return self._tasks_dir

    def files_under(self, top):
        return [p for p in self.texts if p.startswith(top + os.sep)]

    def read(self, path):
        return self.texts[path]

    def has(self, path):
        return path in self.texts


class RevProject(TextFiles):
    """A data root as the commit `rev` has it, read from git's objects in two calls instead of from a worktree: the
    sdd-decisions plugin runs `sdd blockers --main`, which needs nothing else, every minute. `dirs` limits it to those
    of `DIRS`, so a file of a kind the caller never reads can't fail it."""

    def __init__(self, proj, rev, dirs=None):
        rel, repo = proj.rel, proj.repo
        tops = [os.path.normpath(os.path.join(rel, x))
                for x in (dirs or (*(doc for doc, *_ in PROJECT_DOCS.values()), *self.DIRS))]
        paths = [p for p in repo.list_files(*tops, rev=rev) if p.endswith(".md")]
        super().__init__(proj.root, proj.mode, {os.path.join(proj.root, os.path.relpath(p, rel)): text
                                                for p, text in repo.batch_read_blobs(rev, paths).items()})


def frozen(items):
    """The items by name with nothing in them that can be changed: a `meta` is read-only and its lists are tuples."""
    freeze = lambda meta: MappingProxyType({k: tuple(v) if isinstance(v, list) else v for k, v in meta.items()})
    return MappingProxyType({name: x._replace(meta=freeze(x.meta)) for name, x in items.items()})


@dataclasses.dataclass(frozen=True, eq=False)
class Snapshot:
    """The whole data root read once: no query on it reaches git or the filesystem again. Each kind of file is parsed
    when first asked for, so one that is malformed only fails who reads that kind."""

    files: TextFiles

    @property
    def root(self):
        return self.files.root

    @functools.cached_property
    def tasks(self) -> Mapping[str, Task]:
        return frozen(self.files.tasks())

    @functools.cached_property
    def questions(self) -> Mapping[str, Question]:
        return frozen(self.files.questions())

    @functools.cached_property
    def ideas(self) -> Mapping[str, Idea]:
        return frozen(self.files.ideas())

    @functools.cached_property
    def specs(self) -> Mapping[str, Spec]:
        return frozen(self.files.specs())

    @functools.cached_property
    def records(self) -> Mapping[str, Record]:
        return frozen(self.files.all_records())

    @functools.cached_property
    def graph(self) -> Graph:
        return Graph.from_tasks(self.tasks)

    def records_of(self, kind):
        return {name: r for name, r in self.records.items() if r.kind is kind}

    def get(self, slug):
        return find_task(self.tasks, slug)


class Loaded:
    """A snapshot with the briefs' parts rendered once, for commands that build many briefs."""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.files = snapshot.files
        self.rendered = {}
        self.checks = {}

    @functools.cached_property
    def tasks(self):
        return self.snapshot.tasks

    @functools.cached_property
    def questions(self):
        return self.snapshot.questions

    @functools.cached_property
    def specs(self):
        return self.snapshot.specs

    @functools.cached_property
    def records(self):
        return self.snapshot.records

    @functools.cached_property
    def graph(self):
        return Graph.from_tasks(self.tasks)

    def review_checks(self, path):
        if path not in self.checks:
            self.checks[path] = review_checks(self.files, path)[0]
        return self.checks[path]


def find_task(tasks, slug):
    t = tasks.get(slug)
    if not t:
        raise Error(f"unknown task: {slug}")
    return t


# --- links ---------------------------------------------------------------------------------


def without_code(text):
    """`text` with fenced blocks and code spans blanked, so code like `f[a](b)` isn't read as a link."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    return CODE_SPAN_RE.sub(blank, FENCE_RE.sub(blank, text))


def escaped(text, i):
    """Whether the character at `i` is escaped by an odd run of backslashes before it."""
    n = i
    while n and text[n - 1] == "\\":
        n -= 1
    return (i - n) % 2 == 1


def relative_links(text, plain=None):
    """The matches of each relative inline link outside code (`plain`: `text` with code blanked, if at hand); group 2 is
    its target. An escaped `\\]` is text, not the end of a label."""
    outside = {m.start() for m in LINK_RE.finditer(without_code(text) if plain is None else plain)}
    return [m for m in LINK_RE.finditer(text) if m.start() in outside and not escaped(text, m.start()) and not NOT_RELATIVE_RE.match(m.group(2))]


def link_targets(text):
    """(target, file part) of each relative inline link outside code."""
    for m in relative_links(text):
        yield m.group(2), m.group(2).partition("#")[0]


def retarget(text, fn):
    """`text` with the target of each relative inline link outside code replaced by `fn(target)`."""
    out, last = [], 0
    for m in relative_links(text):
        out += [text[last:m.start(2)], fn(m.group(2))]
        last = m.end(2)
    return "".join(out) + text[last:]


def label_start(text):
    """Where the `[` opening the link label that `text` ends in is, or None: brackets nest, and a label never spans a
    blank line."""
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        if text[i] == "\n" and not text[text.rfind("\n", 0, i) + 1:i].strip():
            return None
        if escaped(text, i):
            continue
        if text[i] == "[" and not depth:
            return i
        depth += {"]": 1, "[": -1}.get(text[i], 0)
    return None


def drop_links(text, drop):
    """`text` with each relative inline link outside code whose target `drop(target)` accepts replaced by its text, and
    the targets it dropped. A link inside a dropped one's label is dropped first, so nested ones leave only text."""
    plain = without_code(text)
    out, out_plain, last, dropped = "", "", 0, []
    for m in relative_links(text, plain):
        close = LINK_END_RE.match(text, m.end(2))
        if m.start() < last or not close or not drop(m.group(2)):
            continue
        # Searched in what was already rewritten, so an outer link finds the label an inner one left.
        head, head_plain = out + text[last:m.start()], out_plain + plain[last:m.start()]
        start = label_start(head_plain)
        if start is None:
            # No label: not a link to a reader, but `validate` reads the target as one.
            out, out_plain = head, head_plain
        else:
            begin = start - 1 if start and head_plain[start - 1] == "!" else start
            out, out_plain = head[:begin] + head[start + 1:], head_plain[:begin] + head_plain[start + 1:]
        last = close.end()
        dropped.append(m.group(2))
    return out + text[last:], dropped


def relocated(target, src_dir, dest_dir):
    path, sep, fragment = target.partition("#")
    return os.path.relpath(os.path.normpath(os.path.join(src_dir, path)), dest_dir) + sep + fragment


# --- records, readiness and areas ----------------------------------------------------------


def record_meta(text):
    """Returns (meta, legacy): legacy ADRs have `# title` and `- Status:`/`- Date:` bullets instead of frontmatter."""
    meta = parse_frontmatter(text)
    if meta is not None:
        return meta, False
    title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), "")
    status = (LEGACY_STATUS_RE.search(text) or [None, "accepted"])[1]
    date = (LEGACY_DATE_RE.search(text) or [None, ""])[1]
    meta = {"title": title, "status": status, "date": date}
    if status.startswith("superseded by "):
        meta["status"], meta["superseded-by"] = "superseded", [status[len("superseded by "):].strip()]
    return meta, True


def record_body(text):
    """The part of an accepted record that changes only with the user's agreement: everything but the frontmatter,
    `## Errata` and `## Review checks`.

    Review checks are how reviewers verify the decision or rule holds, so they may grow as reviews learn, unlike it.
    """
    m = FRONTMATTER_RE.match(text)
    body = text[m.end():] if m else text
    return re.sub(rf"^## (Errata|{CHECKS_SECTION})\n.*?(?=^## |\Z)", "", body, flags=re.S | re.M).strip()


def frozen_wording(text):
    """`record_body` with the targets of relative links left out: such a link is history, so pointing one where its
    file moved changes no decision. A URL is part of the wording."""
    return retarget(record_body(text), lambda target: "")


def review_checks(files, path):
    """The bullets of a `## Review checks` section (indented lines continue the previous one), and the lines that are neither."""
    bullets, prose = [], []
    for line in files.sections(path).get(CHECKS_SECTION, "").splitlines():
        if line.startswith("- "):
            bullets.append(line)
        elif line.startswith(" ") and bullets:
            bullets[-1] += "\n" + line
        elif line.strip():
            prose.append(line)
    return bullets, prose


def record_refs(records, kind, tasks, specs):
    """How many tasks and specs link each record: the most referenced ADRs are the project's foundations."""
    refs = {name: 0 for name in records}
    for items in (tasks.values(), specs.values()):
        for item in items:
            for a in item.meta.get(kind.link) or []:
                if a in refs:
                    refs[a] += 1
    return refs


def task_specs(meta):
    """The specs a task links, whole (`spec:`) or through their summary (`uses:`)."""
    return [*(meta.get("spec") or []), *(s for s in meta.get("uses") or [] if s not in (meta.get("spec") or []))]


def linked_records(meta):
    """The ADRs and business rules a task, spec, question or idea links."""
    return [name for kind in KINDS for name in meta.get(kind.link) or []]


def in_force(records, names):
    """The records `names` link to, each followed by the ones that changed it since: its amendments, recursively,
    or, once it is superseded, only its successors, which state what holds. A decision is read with every change to
    it, or a worker follows one that no longer holds. A retired record has none, and an amendment the record
    restated (superseded by it) is left out: the record already says it.

    Yields (name, via) in reading order: via is None for a name in `names` (unknown ones included, not followed),
    else (relation, the record it relates to). A record linked in `names` is read at its own place, never as a follower.
    Depth first with a stack of its own: a chain of changes can be longer than Python's recursion limit."""
    seen, stack = set(), [iter([(name, None) for name in names])]
    while stack:
        name, via = next(stack[-1], (None, None))
        if name is None:
            stack.pop()
            continue
        if name in seen:
            continue
        seen.add(name)
        yield name, via
        r = records.get(name)
        if r is None or r.meta.get("status") == "retired":
            continue
        # Superseded with no successor left (it was deleted): no longer in force, and nothing follows it.
        key, relation = ("superseded-by", "supersedes") if r.meta.get("status") == "superseded" else ("amended-by", "amends")
        stack.append(iter([(x, (relation, name)) for x in r.meta.get(key) or []
                           if x in records and x not in names and not (key == "amended-by" and name in (records[x].meta.get("superseded-by") or []))]))


def consolidation_candidates(adrs, tasks):
    """Accepted ADRs that live amendments change, directly or through each other, most amended first:
    (name, own, shared, live tasks linking any of them). Own amendments change only this ADR, so restating it in place
    supersedes them; shared ones also change others and stay in force for them (maintenance.md).
    Superseded records are left out: a restated record already took them in. So are legacy ones, which have no
    frontmatter to record a successor in."""
    live = {n: r for n, r in adrs.items() if r.meta.get("status") in LIVE_STATUSES and not r.legacy}
    parents = {n: [p for p in r.meta.get("amends") or [] if p in live] for n, r in live.items()}
    roots, visiting = {}, set()

    def roots_of(n):
        # Iterative, since an `amends` chain can be longer than Python's recursion limit; a parent still being visited
        # is an `amends` cycle and counts as having no roots.
        stack = [n]
        while stack:
            x = stack[-1]
            if x in roots:
                stack.pop()
            elif x not in visiting:
                visiting.add(x)
                stack += [p for p in parents[x] if p not in roots and p not in visiting]
            else:
                roots[x] = {x} if not parents[x] else set().union(*(roots.get(p, set()) for p in parents[x]))
                stack.pop()
        return roots[n]

    found = {}
    for n in live:
        if parents[n]:
            for root in roots_of(n):
                own, shared = found.setdefault(root, ([], []))
                (own if len(roots_of(n)) == 1 else shared).append(n)
    out = []
    for root, (own, shared) in found.items():
        if live[root].meta.get("status") != "accepted":
            continue
        chain = {root, *own, *shared}
        linked = sum(1 for t in tasks.values() if t.state != "done" and chain & set(t.meta.get(ADR.link) or []))
        out.append((root, own, shared, linked))
    return sorted(out, key=lambda c: (-len(c[1]) - len(c[2]), c[0]))


def deferred(q, tasks):
    """An open question waiting on tasks that aren't done yet stays out of the default list."""
    pending = [s for s in q.meta.get("revisit") or [] if tasks.get(s, Task(None, None, None, {})).state != "done"]
    return q.state == "open" and pending


def idea_waiting(idea, tasks):
    """The tasks an open idea waits on: planning it before they are done designs against code that doesn't exist yet."""
    return [s for s in idea.meta.get("after") or [] if tasks.get(s, Task(None, None, None, {})).state != "done"]


def idea_state(idea, tasks):
    if idea.state != "open":
        return idea.state
    waiting = idea_waiting(idea, tasks)
    return f"waiting on {','.join(waiting)}" if waiting else "ready"


def stale_question(q, tasks):
    """An open question whose linked tasks are all done: the work it was raised on shipped without it.
    A deferred one is waiting on other work, not forgotten."""
    linked = [*(q.meta.get("tasks") or []), *(q.meta.get("blocks") or [])]
    return (q.state == "open" and bool(linked) and not deferred(q, tasks)
            and all(tasks.get(s, Task(None, None, None, {})).state == "done" for s in linked))


def check_areas(areas):
    """Fails on an area that can't be written into a frontmatter list or a review marker's `areas=` and read back as
    itself: the list is split on commas, the marker's fields on whitespace."""
    for a in areas:
        if not a or spaced(a) or any(c in a for c in ",[]"):
            raise Error(f"invalid area {a!r}: an area is a non-empty path without whitespace, commas or brackets")


def spaced(area):
    return any(c.isspace() for c in area)


def spaced_areas(path, name, meta):
    """Warnings for the areas written before whitespace was refused."""
    return [f"{path}: area {a!r} has whitespace, which a review marker's `areas=` can't carry; replace it with `sdd set {name} --areas <area>...`"
            for a in meta.get("areas") or [] if spaced(a)]


def retired_as(meta):
    into = meta.get("into") or []
    return f"a detail, now described in {'spec' if len(into) == 1 else 'specs'} {', '.join(into)}" if into else "no longer in force"


def area_matches(wanted, areas):
    """`backend` matches `backend` and `backend/auth`: area paths go from generic to specific."""
    return any(a == w or a.startswith(w + "/") for w in wanted for a in areas)


def unmet(g, slug, tasks):
    return [p for p in g.prereqs(slug) if tasks.get(p, Task(None, None, None, {})).state != "done"]


def open_blockers(questions, slug):
    return sorted(q for q, v in questions.items() if v.state == "open" and slug in (v.meta.get("blocks") or []))


def unaccepted(records, meta):
    """The proposed records a task's brief would read: what they decide isn't agreed yet, so building on it may be redone."""
    return [name for name, _ in in_force(records, linked_records(meta)) if name in records and records[name].meta.get("status") == "proposed"]


def not_ready(g, slug, tasks, questions, records):
    """Why a task can't start: unmet prerequisites, open blocking questions and proposed records, for messages."""
    return (unmet(g, slug, tasks) + [f"question {q}" for q in open_blockers(questions, slug)]
            + [f"proposed {r} (`sdd accept`)" for r in unaccepted(records, tasks[slug].meta)])


def check_dag(tasks):
    cycle = Graph.from_tasks(tasks).find_cycle()
    if cycle:
        raise Error("dependency cycle: " + " -> ".join(cycle))


def downstream(g, slugs):
    """The given tasks plus everything that transitively depends on them."""
    seen, stack = set(), list(slugs)
    while stack:
        s = stack.pop()
        if s not in seen:
            seen.add(s)
            stack.extend(g.dependents(s))
    return seen
