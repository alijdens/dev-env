"""What a worker or reviewer reads about a task: `show`, its review checks, the brief, and what the briefs cost."""
import dataclasses
import os
import re
import statistics

from ..errors import Error
from ..project import (ADR, ADR_FULL_ONLY, ANSWERED_FULL_ONLY, CHECKS_SECTION, DEPENDENT_FULL_ONLY, FRONTMATTER_RE, KINDS, LIVE_STATUSES,
                       PROJECT_DOCS, STARTABLE, Loaded, area_matches, find_task, in_force, linked_records, not_ready, retired_as, task_specs)
from .review import find_pr, fixes_range, marker_field, pr_markers


def linked_questions(questions, slug):
    return [(s, q) for s, q in sorted(questions.items()) if slug in (q.meta.get("tasks") or []) or slug in (q.meta.get("blocks") or [])]


@dataclasses.dataclass(frozen=True)
class Show:
    slug: str
    state: str
    title: str
    file: str
    areas: tuple
    meta: dict  # claimed, needs, user-review, worker, escalated: those the task has
    prereqs: tuple  # (slug, state or "missing")
    dependents: tuple
    records: tuple  # (link key, (path, or "<name> (missing)", ...))
    specs: tuple
    uses: tuple | None
    questions: tuple  # (slug, state, blocks this task, path)
    waiting_on: tuple | None  # a startable task's blockers, else None


def show_of(data, slug):
    tasks, questions, g, records, specs = data.tasks, data.questions, data.graph, data.records, data.specs
    t = find_task(tasks, slug)
    state_of = lambda s: tasks[s].state if s in tasks else "missing"
    spec_path = lambda s: specs[s].path if s in specs else s + " (missing)"
    return Show(
        slug, t.state, t.meta.get("title", ""), t.path, tuple(t.meta.get("areas") or ()),
        {k: t.meta[k] for k in ("claimed", "needs", "user-review", "worker", "escalated") if t.meta.get(k)},
        tuple((p, state_of(p)) for p in g.prereqs(slug)), tuple((d, state_of(d)) for d in g.dependents(slug)),
        tuple((kind.link, tuple(records[a].path if a in records and records[a].kind is kind else a + " (missing)" for a in t.meta.get(kind.link) or []))
              for kind in KINDS),
        tuple(map(spec_path, t.meta.get("spec") or [])), tuple(map(spec_path, t.meta["uses"])) if t.meta.get("uses") else None,
        tuple((s, q.state, slug in (q.meta.get("blocks") or []), q.path) for s, q in linked_questions(questions, slug)),
        tuple(not_ready(g, slug, tasks, questions, records)) if t.state in STARTABLE else None)


def show(snapshot, slug):
    """A task's state, file, dependencies, linked records, specs and questions, and whether it is ready."""
    return show_of(snapshot, slug)


def format_show(s):
    lines = [f"slug: {s.slug}", f"state: {s.state}", f"title: {s.title}", f"file: {s.file}", f"areas: {', '.join(s.areas)}".rstrip()]
    for key, label in (("claimed", "claimed"), ("needs", "needs"), ("user-review", "user review"), ("worker", "worker"), ("escalated", "escalated")):
        if key in s.meta:
            lines.append(f"{label}: {', '.join(s.meta[key]) if key == 'needs' else s.meta[key]}")
    lines.append("prereqs:" + "".join(f"\n  {p}\t{state}" for p, state in s.prereqs))
    lines.append("dependents:" + "".join(f"\n  {d}\t{state}" for d, state in s.dependents))
    lines += [f"{link}:" + "".join(f"\n  {x}" for x in paths) for link, paths in s.records]
    lines.append("specs:" + "".join(f"\n  {x}" for x in s.specs))
    if s.uses is not None:
        lines.append("uses:" + "".join(f"\n  {x}" for x in s.uses))
    lines.append("questions:" + "".join(f"\n  {q}\t{state}{' (blocks this task)' if blocks else ''}\t{path}" for q, state, blocks, path in s.questions))
    if s.waiting_on is not None:
        lines.append("ready: " + ("yes" if not s.waiting_on else "no, waiting on " + ", ".join(s.waiting_on)))
    return "".join(f"{line}\n" for line in lines)


@dataclasses.dataclass(frozen=True)
class Checks:
    name: str
    areas: tuple
    title: str
    bullets: tuple


def checks_of(data, wanted_areas=(), task=None):
    records, specs = data.records, data.specs
    areas, linked = list(wanted_areas), set()
    if task:
        t = find_task(data.tasks, task)
        # What the brief reads, not everything in its records' areas: a record's areas are far wider than one change,
        # and most of their checks wouldn't apply. Not `uses:`: a task that only relies on a component isn't reviewed
        # against it.
        linked = {name for name, _ in in_force(records, linked_records(t.meta))} | set(t.meta.get("spec") or [])
    live = {n: a for n, a in records.items() if a.meta.get("status") in LIVE_STATUSES}
    out = []
    for name, item in sorted(list(live.items()) + list(specs.items())):
        if (areas or task) and name not in linked and not area_matches(areas, item.meta.get("areas") or []):
            continue
        bullets = data.review_checks(item.path)
        if bullets:
            out.append(Checks(name, tuple(item.meta.get("areas") or ()), item.meta.get("title", ""), tuple(bullets)))
    return out


def checks(snapshot, area=(), task=None):
    """Project-specific review checks: the `## Review checks` of ADRs, business rules and specs in the given areas, or of
    those a task's brief reads (plus the given areas, if any)."""
    return checks_of(Loaded(snapshot), area, task)


def format_checks(groups):
    return "".join(f"{c.name}\t{','.join(c.areas)}\t{c.title}\n" + "".join("  " + b.replace("\n", "\n  ") + "\n" for b in c.bullets) for c in groups)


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
    status = format_show(show_of(data, slug)).rstrip()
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
    checks_text = format_checks(checks_of(data, [], slug)).rstrip()
    parts.append(("review checks (sdd checks --task)", checks_text, len(checks_text.encode()), None))
    return parts


def pr_part(title, text):
    return (title, text, len(text.encode()), None)


def fix_parts(code_repo, host, slug):
    """The PR's description and the latest review, for the worker that fixes it: the review must be of the checked-out commit."""
    number = find_pr(host, slug)
    description = host.pr_body(number)
    reviews = [m for m in pr_markers(host, number) if m.kind == "sdd-review"]
    if not reviews:
        raise Error(f"PR #{number} has no sdd-review comment to fix")
    latest = reviews[-1]
    head, commit = code_repo.rev_parse("HEAD"), marker_field(latest, "commit")
    if not (head.startswith(commit) or commit.startswith(head)):
        raise Error(f"the latest review (comment {latest.id}) is of commit {commit}, but HEAD is {head}: "
                    "check out the commit it reviewed, or wait for the review of this one")
    return [pr_part(f"PR #{number} description", description.rstrip()), pr_part(f"latest review: comment {latest.id}", latest.body.rstrip())]


def rereview_parts(host, slug, warnings):
    """The earlier reviews and decisions on the PR, and the commits the fixes made. A review of a branch with no PR
    yet, or with the host out of reach, is the first one: it only says so in `warnings`."""
    try:
        markers = pr_markers(host, find_pr(host, slug))
        fixes = fixes_range(markers)
    except Error as e:
        warnings.append(f"sdd: no earlier reviews read: {e}")
        return []
    parts = [pr_part(f"{m.kind} comment {m.id}", m.body.rstrip()) for m in markers]
    return parts + ([pr_part("fixes since the last review (git diff range)", fixes)] if fixes else [])


@dataclasses.dataclass(frozen=True)
class Brief:
    slug: str
    parts: list  # (title, text, bytes, doc)
    warnings: list


def brief(snapshot, code_repo, host, slug, review=False, fix=False, full=False):
    """A task and everything linked to it, review checks included so a worker keeps them from the start: what `working.md`
    asks a worker to read, and with `review` what `reviewing.md` asks a reviewer to read. ADRs, specs the task only uses and
    answered questions are cut to what binds the work unless `full`. `fix` adds the PR's description and the latest review,
    and `review` the earlier reviews and decisions and the commits the fixes made. `code_repo` and `host` are only reached
    with `fix` or `review`."""
    warnings = []
    parts = brief_parts(Loaded(snapshot), slug, review, full)
    if fix:
        parts += fix_parts(code_repo, host, slug)
    elif review:
        parts += rereview_parts(host, slug, warnings)
    return Brief(slug, parts, warnings)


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


def cost(snapshot, area=(), top=15):
    """What the docs cost to read: each ADR, rule and spec by the bytes it adds to the live tasks' briefs, summed over the
    tasks that load it (`top` of them, most first), after how long those briefs are: {tasks, median, p90, largest, docs}."""
    data = Loaded(snapshot)
    sizes, docs = brief_costs(data)
    if not sizes:
        return {"tasks": 0, "docs": []}
    values = sorted(sizes.values())
    largest = max(sizes, key=lambda s: (sizes[s], s))
    rows = []
    for (kind, name), loads in docs.items():
        item = data.specs[name] if kind == "spec" else data.records[name]
        if not area or area_matches(area, item.meta.get("areas") or []):
            rows.append({"product": sum(loads), "bytes": max(loads), "tasks": len(loads), "kind": kind, "name": name})
    return {"tasks": len(sizes), "median": int(statistics.median(values)), "p90": values[-(-9 * len(values) // 10) - 1],
            "largest": {"slug": largest, "bytes": sizes[largest]}, "docs": sorted(rows, key=lambda r: (-r["product"], r["name"]))[:top]}
