"""Read-only queries over a project's task data."""
import dataclasses
import os

from ..errors import Error
from ..ports import VcsError
from ..project import (ADR, AGENT_FILES, CITE_MAX_BYTES, CITE_RE, GUIDANCE_RE, KINDS, DataFiles, Graph, LIVE_STATUSES, MARKER_RE, OPEN_STATES,
                       PROJECT_DOCS, RULE, RULES_LISTED, STARTABLE, area_matches, consolidation_candidates, deferred, downstream, find_task, idea_state,
                       idea_waiting, linked_records, not_ready, open_blockers, record_refs, split_sections, stale_question, task_specs, try_toplevel,
                       unaccepted, unmet)
from .common import REMOTE, default_branch, sync_with_main, text_at


def root(proj):
    return {"root": proj.root, "mode": proj.mode}


def list_tasks(proj, state=None):
    """The tasks, in `state` if given: [{slug, state, date, title, claimed, areas, after, spec, uses, needs, worker, user_review}]."""
    return [{"slug": slug, "state": t.state, "date": t.date, "title": t.meta.get("title", ""), "claimed": t.meta.get("claimed", ""),
             **{k: t.meta.get(k) or [] for k in ("areas", "after", "spec", "uses", "needs")}, "worker": t.meta.get("worker", ""),
             "user_review": t.meta.get("user-review", "")}
            for slug, t in proj.tasks().items() if not state or t.state == state]


@dataclasses.dataclass(frozen=True)
class Ready:
    data: dict  # {cycle, [target, done, closure, stuck,] ready: [{slug, state, title, behind, needs, worker, user_review[, chain]}]}
    warnings: list

    def json(self):
        return self.data


def ready(snapshot, target=None):
    """The startable tasks whose prerequisites are done, those freeing the most work first; with `target`, only those it
    waits on, longest chain to it first."""
    tasks, questions, records, g = snapshot.tasks, snapshot.questions, snapshot.records, snapshot.graph
    ready = [s for s, t in tasks.items() if t.state in STARTABLE and not not_ready(g, s, tasks, questions, records)]
    cycle = g.find_cycle()
    if cycle and target is not None:
        raise Error("dependency cycle: " + " -> ".join(cycle))
    warnings = []
    if cycle:
        # Unrelated work can still go ahead, but nothing would otherwise say why these never show up.
        warnings.append(f"dependency cycle: {' -> '.join(cycle)} (these tasks can never start; fix with `sdd dep rm`)")
    result = {"cycle": cycle or None}
    if target is not None:
        ready, behind, chain, closure, stuck = toward(g, tasks, questions, records, ready, target, warnings)
        result.update(target=target, done=tasks[target].state == "done", closure=sorted(closure), stuck=stuck)
        order = lambda s: (-chain[s], -behind[s], s)
    else:
        # The tasks waiting behind each one, transitively, so whoever picks the next task can
        # start the one that frees the most work.
        behind = {s: len(downstream(g, [s])) - 1 for s in ready}
        order = lambda s: (-behind[s], s)
    rows = []
    for slug in sorted(ready, key=order):
        t = tasks[slug]
        rows.append({"slug": slug, "state": t.state, "title": t.meta.get("title", ""), "behind": behind[slug], "needs": list(t.meta.get("needs") or []),
                     "worker": t.meta.get("worker", ""), "user_review": t.meta.get("user-review", ""),
                     **({"chain": chain[slug]} if target is not None else {})})
    return Ready({**result, "ready": rows}, warnings)


def toward(g, tasks, questions, records, ready, target, warnings):
    """The ready tasks the target still waits on, with the work waiting behind each on the way to
    it and the unfinished tasks on its longest chain to it, target included.

    All of the target's unfinished prerequisites must be done before it starts, so the order that
    gets there soonest starts the longest chain first. Adds to `warnings` what the closure waits on
    that finishing ready tasks won't free: open questions, proposed records, `needs`, work already in
    progress, unknown prerequisites, and returns them too, with the closure. Assumes the graph has no cycle."""
    t = find_task(tasks, target)
    if t.state == "done":
        warnings.append(f"{target} is already done")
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
            warnings.append(f"{target} itself: {', '.join(reasons)}")
        elif reasons:
            stuck.append(f"{s} ({', '.join(reasons)})")
    if stuck:
        warnings.append(f"{target} also waits on: " + "; ".join(stuck))
    return ready, behind, chain, closure, held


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


@dataclasses.dataclass(frozen=True)
class Questions:
    rows: list  # {slug, state, deferred, title, tasks, blocks, asked}
    revisit: dict  # slug -> the tasks a deferred question waits on

    def json(self):
        return self.rows


def questions(proj, task=None, arch=None, rule=None, include_all=False, since=None, stale=False):
    """The open questions, or all with `include_all`, by priority: most blocked tasks, most linked tasks, oldest."""
    questions = proj.questions()

    def priority(item):
        # Open first; among them, the ones holding back the most work, then the oldest.
        slug, q = item
        return (q.state != "open", -len(q.meta.get("blocks") or []), -len(q.meta.get("tasks") or []), q.meta.get("asked", ""), slug)

    all_tasks, rows, revisit = proj.tasks(), [], {}
    added = questions_added_since(proj, since) if since else None
    for slug, q in sorted(questions.items(), key=priority):
        tasks, blocks = q.meta.get("tasks") or [], q.meta.get("blocks") or []
        if (q.state != "open" or deferred(q, all_tasks)) and not include_all:
            continue
        if added is not None and slug not in added:
            continue
        if stale and not stale_question(q, all_tasks):
            continue
        if task and task not in tasks and task not in blocks:
            continue
        if arch and arch not in (q.meta.get(ADR.link) or []):
            continue
        if rule and rule not in (q.meta.get(RULE.link) or []):
            continue
        if deferred(q, all_tasks):
            revisit[slug] = list(q.meta["revisit"])
        rows.append({"slug": slug, "state": q.state, "deferred": bool(deferred(q, all_tasks)), "title": q.meta.get("title", ""),
                     "tasks": tasks, "blocks": blocks, "asked": q.meta.get("asked", "")})
    return Questions(rows, revisit)


def questions_added_since(proj, rev):
    """Slugs of the questions whose file was added after `rev`, so a run can report what it raised."""
    if proj.mode == "local":
        raise Error("local mode: the data isn't in git, --since has no history to read")
    try:
        added = proj.repo.diff_names(rev, "HEAD", os.path.relpath(proj.questions_dir, proj.repo.path), added=True, renames=True)
    except VcsError as e:
        raise Error(f"git diff {rev}..HEAD failed:\n{e.detail}") from None
    return {os.path.basename(p)[:-3] for p in added if p.endswith(".md")}


def ideas(proj, ready=False, area=(), include_all=False):
    """The open ideas, or all with `include_all`, ready to plan first, then oldest: [{slug, state, title, areas, raised}]."""
    tasks = proj.tasks()
    rows = []
    for slug, i in proj.ideas().items():
        if i.state != "open" and not include_all:
            continue
        if ready and (i.state != "open" or idea_waiting(i, tasks)):
            continue
        if area and not area_matches(area, i.meta.get("areas") or []):
            continue
        rows.append((i.state != "open", bool(idea_waiting(i, tasks)), i.meta.get("raised", ""), slug, i))
    return [{"slug": slug, "state": idea_state(i, tasks), "title": i.meta.get("title", ""), "areas": list(i.meta.get("areas") or []),
             "raised": i.meta.get("raised", "")} for *_, slug, i in sorted(rows, key=lambda r: r[:4])]


@dataclasses.dataclass(frozen=True)
class Records:
    amended: bool
    rows: list  # amended: {name, amendments, linked, own, shared} with [(name, proposed)]; else {name, status, refs, areas, title}


def records(proj, kind, area=None, include_all=False, amended=False):
    """The ADRs or business rules (`kind`) in force, or all with `include_all`, most referenced first; with `amended`, the accepted
    ones to restate in place, most amended first."""
    records = proj.records(kind)
    if amended:
        marked = lambda names: [(n, records[n].meta.get("status") == "proposed") for n in names]
        return Records(True, [{"name": name, "amendments": len(own) + len(shared), "linked": linked, "own": marked(own), "shared": marked(shared)}
                              for name, own, shared, linked in consolidation_candidates(records, proj.tasks())
                              if not area or area_matches(area, records[name].meta.get("areas") or [])])
    refs = record_refs(records, kind, proj.tasks(), proj.specs())
    rows = []
    for name, a in sorted(records.items(), key=lambda kv: (-refs[kv[0]], kv[0])):
        if area and not area_matches(area, a.meta.get("areas") or []):
            continue
        if not include_all and a.meta.get("status") not in LIVE_STATUSES:
            continue
        rows.append({"name": name, "status": a.meta.get("status", ""), "refs": refs[name], "areas": list(a.meta.get("areas") or []),
                     "title": a.meta.get("title", "")})
    return Records(False, rows)


def areas(proj):
    """{area: how many ADRs, business rules, specs and tasks name it}, by area."""
    counts = {}
    for items in (*(proj.records(kind).values() for kind in KINDS), proj.specs().values(), proj.tasks().values()):
        for item in items:
            for area in item.meta.get("areas") or []:
                counts[area] = counts.get(area, 0) + 1
    return dict(sorted(counts.items()))


def data_excludes(rel):
    """git pathspecs, from a repo's top, that leave out the task data of a data root at `rel`."""
    if rel != ".":
        return [f":(exclude){rel}"]
    # The root is the whole repo, so only the data's own files: code may use the same directory names, such as `arch/`.
    files = [doc[0] for doc in PROJECT_DOCS.values()] + [f"{d}/*{end}" for d in DataFiles.DIRS for end in (".md", ".gitkeep")]
    return [f":(exclude){f}" for f in files]


def citations(vcs, paths, skip=None):
    """(prefix, name, file, line) for each `adr: <name>` or `rule: <name>` in the text files under `paths`, leaving out
    binaries, what git ignores, and the data under `skip` (the data root, whose files mention records by design)."""
    out = []
    for path in paths:
        if not vcs.exists(path):
            raise Error(f"no such file or directory: {path}")
        top = os.path.normpath(os.path.join(vcs.path, path))
        repo = try_toplevel(vcs.for_path(top if vcs.is_dir(top) else os.path.dirname(top)))
        hits = grep_citations(vcs.for_path(repo), top, skip) if repo else walk_citations(vcs, top, skip)
        for path, lineno, text in hits:
            out += [(m.group(1), m.group(2), path, lineno) for m in CITE_RE.finditer(text)]
    return out


def grep_citations(repo, top, skip):
    # One `git grep` instead of reading every file: it skips binaries (-I) and ignored files, and stays fast on
    # large repos. The pattern is a coarse ERE that works on any platform's regex engine; CITE_RE filters exactly.
    spec = [os.path.relpath(top, repo.path)]
    if skip and not os.path.relpath(skip, repo.path).startswith(".."):
        spec += data_excludes(os.path.relpath(skip, repo.path))
    return [(os.path.join(repo.path, path), lineno, line)
            for path, lineno, line in repo.grep(r"(adr|rule):[[:space:]]*[0-9]{4}-[0-9]{2}-[0-9]{2}-", *spec)]


def walk_citations(vcs, top, skip):
    """Outside a repo: every text file under `top` that no hidden directory holds."""
    hits = []
    for path in vcs.list_files(top, hidden=False):
        if skip and os.path.abspath(path).startswith(skip + os.sep):
            continue
        try:
            if vcs.file_size(path) > CITE_MAX_BYTES:
                continue
            data = vcs.read_bytes(path)
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        hits += [(path, i, line) for i, line in enumerate(data.decode(errors="ignore").splitlines(), 1)]
    return hits


def context(snapshot, vcs, area=(), grep=(), path=()):
    """A reading list for planning: foundations, the ADRs, business rules and specs matching the areas, words or the
    code under `path` (relative to `vcs`) that cites them, and the work, questions and ideas around them. Business rules
    bind features in any area, so the others are listed too while there are few."""
    tasks, specs, questions, ideas = snapshot.tasks, snapshot.specs, snapshot.questions, snapshot.ideas
    adrs, rules = snapshot.records_of(ADR), snapshot.records_of(RULE)
    refs = {**record_refs(adrs, ADR, tasks, specs), **record_refs(rules, RULE, tasks, specs)}
    words = [w.lower() for w in grep]
    cited = {(prefix, name) for prefix, name, _, _ in citations(vcs, path)}
    in_code = {name for prefix, name in cited if name in {ADR.cite: adrs, RULE.cite: rules}[prefix]}

    def matches(path, meta):
        if area and area_matches(area, meta.get("areas") or []):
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

    def line(n, r):
        return {"name": n, "status": r.meta.get("status", ""), "refs": refs[n], "title": r.meta.get("title", ""),
                **{k: list(r.meta[k]) for k in ("superseded-by", "amended-by") if r.meta.get(k)}, "cited": n in in_code}

    others = [n for n in live_rules if n not in matched_rules]
    by_area = None
    if len(live_rules) > RULES_LISTED and others:
        by_area = {}
        for n in others:
            for a in rules[n].meta.get("areas") or ["(no area)"]:
                by_area[a] = by_area.get(a, 0) + 1
        by_area = {"count": len(others), "areas": dict(sorted(by_area.items()))}
    relevant = set(foundations if not matched else []) | set(matched) | set(matched_rules)
    return {
        "filtered": bool(area or words or path),
        "threshold": threshold,
        "foundations": [line(n, adrs[n]) for n in sorted(foundations, key=lambda n: -refs[n])],
        "adrs": [line(n, adrs[n]) for n in sorted(matched, key=lambda n: (adrs[n].meta.get("status") != "accepted", -refs[n], n))],
        "rules": [line(n, rules[n]) for n in matched_rules],
        # Every other rule in force while there are few, else how many there are by area.
        "other_rules": [line(n, rules[n]) for n in others] if len(live_rules) <= RULES_LISTED else [],
        "other_rules_by_area": by_area,  # {count, areas: {area: rules}}
        "specs": [{"name": n, "title": specs[n].meta.get("title", "")} for n in matched_specs],
        "unknown": sorted(f"{prefix}: {name}" for prefix, name in cited if name not in in_code),
        "tasks": [{"slug": slug, "state": t.state, "title": t.meta.get("title", "")}
                  for slug, t in sorted(tasks.items(), key=lambda kv: (kv[1].state != "done", kv[0]))
                  if relevant & set(linked_records(t.meta)) or set(matched_specs) & set(task_specs(t.meta))],
        "questions": [{"slug": slug, "state": q.state, "title": q.meta.get("title", "")}
                      for slug, q in sorted(questions.items(), key=lambda kv: (kv[1].state != "open", kv[0])) if relevant & set(linked_records(q.meta))],
        "ideas": [{"slug": slug, "state": idea_state(i, tasks), "title": i.meta.get("title", "")}
                  for slug, i in sorted(ideas.items(), key=lambda kv: (kv[1].state != "open", kv[0]))
                  if relevant & set(linked_records(i.meta)) or matches(i.path, i.meta)],
    }


def escalations(proj):
    """How often a light task had to be redone on the default model, from the done tasks: {light, escalated: [{slug, round, title}]}."""
    light = [(slug, t) for slug, t in proj.tasks().items() if t.state == "done" and t.meta.get("worker") == "light"]
    return {"light": len(light), "escalated": [{"slug": slug, "round": t.meta["escalated"], "title": t.meta.get("title", "")}
                                               for slug, t in light if t.meta.get("escalated")]}


def format_escalations(e):
    """`escalations`' result as `sdd escalations` prints it, the summary first: the run's report quotes that line."""
    n, escalated = e["light"], e["escalated"]
    return [f"light: {n} done, {len(escalated)} escalated ({int(100 * len(escalated) / n + 0.5) if n else 0}%)",
            *("\t".join([x["slug"], x["round"], x["title"]]) for x in escalated)]


@dataclasses.dataclass(frozen=True)
class Stale:
    local: bool
    base: str | None  # the remote main branch
    notes: list  # what `fix` did
    problems: list  # why the checkout isn't what main has


def stale(proj, fix=False):
    """Whether the data root's checkout is what main has, so planning doesn't start from a stale view; with `fix`, first
    drops uncommitted changes that already match main and fast-forwards."""
    if proj.mode == "local":
        return Stale(True, None, [], [])
    repo, rel = proj.repo, proj.rel
    base = default_branch(repo)
    repo.fetch(REMOTE, base, retry=False)
    notes = sync_with_main(repo, base, rel)[1] if fix else []
    behind = repo.rev_list_count(f"HEAD..{REMOTE}/{base}", rel)
    dirty = repo.status_porcelain(rel).strip()
    problems = []
    if behind:
        problems.append(f"behind {REMOTE}/{base} by {behind} commits touching {rel}: pull first")
    if dirty:
        problems.append(f"uncommitted changes under {rel}:\n{dirty}")
    return Stale(False, f"{REMOTE}/{base}", notes, problems)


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


@dataclasses.dataclass(frozen=True)
class Docs:
    action: str
    path: str | None  # the doc `new` wrote
    docs: list  # list, check: {name, status, path, issues}


def doc(proj, action, name=None, force=False):
    """The project docs (goal, principles): `new` writes `name`'s template, `list` and `check` read their status."""
    if action == "new":
        if not name:
            raise Error(f"doc new needs a name: {', '.join(PROJECT_DOCS)}")
        path = proj.doc_path(name)
        if proj.vcs.exists(path) and not force:
            raise Error(f"{path} already exists (--force overwrites it)")
        proj.write(path, PROJECT_DOCS[name][2])
        return Docs(action, path, [])
    return Docs(action, None, [{"name": n, "status": status, "path": proj.doc_path(n), "issues": issues}
                               for n in PROJECT_DOCS for status, issues in [doc_status(proj, n)]])


def open_slugs(repo, rev, rel):
    files = repo.list_files(*(os.path.normpath(os.path.join(rel, "tasks", s)) + "/" for s in OPEN_STATES), rev=rev)
    return {os.path.basename(p)[:-3] for p in files if p.endswith(".md")}


def marker_at(repo, rev):
    for name in AGENT_FILES:
        m = MARKER_RE.search(text_at(repo, rev, name))
        if m:
            return m.group(1)
    return None


def changes(proj, code_repo, rev_range, docs=()):
    """What a range of commits of `code_repo` changed, so a project can tell which of its checks to run again: `code` when
    a file outside the task data and the `docs` paths changed, or the `sdd:` line that tells code where the data is;
    `tasks` when only those changed but a task left the open states, for checks that read which tasks are open;
    `docs` otherwise. Markdown isn't docs by default: code may read it as a prompt or a template. {kind, items}."""
    old, _, new = rev_range.partition("..")
    if new.startswith("."):
        raise Error("give a range as A..B (the commits B has that A doesn't diff from A itself, not from a merge base)")
    old, new = old or "HEAD", new or "HEAD"
    for rev in (old, new):
        code_repo.rev_parse(f"{rev}^{{commit}}")
    root, top = os.path.realpath(proj.root), os.path.realpath(code_repo.path)
    rel = os.path.relpath(root, top) if root == top or root.startswith(top + os.sep) else None
    excludes = (data_excludes(rel) if rel else []) + [f":(exclude){p}" for p in docs]
    code = code_repo.diff_names(old, new, ".", *excludes, quoted=True)
    if marker_at(code_repo, old) != marker_at(code_repo, new):
        code.append("the `sdd:` line in " + " or ".join(AGENT_FILES))
    gone = sorted(open_slugs(code_repo, old, rel) - open_slugs(code_repo, new, rel)) if rel else []
    kind, items = ("code", code) if code else ("tasks", gone) if gone else ("docs", [])
    return {"kind": kind, "items": items}


def render(proj, hide_done=False):
    """The dependency graph: {nodes: [{slug, state}], edges: [[prereq, task]]}, without done tasks with `hide_done`."""
    tasks = proj.tasks()
    g = Graph.from_tasks(tasks)
    hidden = {s for s, t in tasks.items() if t.state == "done"} if hide_done else set()
    return {"nodes": [{"slug": n, "state": tasks[n].state if n in tasks else "missing"} for n in sorted(g.nodes - hidden)],
            "edges": [[a, b] for a, b in sorted(g.edges) if a not in hidden and b not in hidden]}
