"""`sdd validate`: what is wrong with the task data, and what grows past what a reader takes in."""
import dataclasses
import os
import re
import statistics
import urllib.parse

from ..errors import Error
from ..project import (ADR, ADR_MAX_LINES, AMENDMENTS_MAX, BRIEF_MAX, CHECKS_AREA_MAX, CHECKS_MAX, CHECKS_SECTION, DATE_RE, KINDS, LIVE_STATUSES,
                       PROJECT_DOCS, RECORD_RE, RECORD_STATUSES, SLUG_RE, SUMMARY_MAX_LINES, Graph, Idea, Loaded, Question, Task, area_matches,
                       consolidation_candidates, frozen_wording, link_targets, linked_records, open_blockers, parse_frontmatter, read_marker,
                       retired_as, review_checks, spaced_areas, stale_question, task_specs, try_toplevel, unmet)
from .briefs import brief_costs
from .common import REMOTE, default_branch
from .settings import SECTION_FOOTER, SECTION_HEADER, format_section, hosting_lines, tooling_url
from .queries import citations, doc_status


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


@dataclasses.dataclass(frozen=True)
class Validation:
    errors: list
    advisories: list  # what `validate` warns about: worth fixing, but nothing fails on it
    counts: dict  # tasks, dependencies, adrs, rules, open_questions, open_ideas


def validate(proj, vcs, code_repo, data_dir=None):
    """Checks the task, question and idea files: frontmatter, dependencies form a DAG, references exist. Without `data_dir`
    (`--dir`), also the code of `code_repo` citing records, and whether its agent file's section is this version's; `vcs`
    is where paths in those findings are relative to."""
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
    if proj.mode == "shared" and not data_dir:
        # Code cites records by name, so a renamed one or one that changed leaves comments pointing at the past.
        # Warnings, not errors: code written before the workflow may cite informally.
        for prefix, name, path, lineno in citations(vcs, [code_repo.path], skip=proj.root):
            r, where = records.get(name), f"{os.path.relpath(path, vcs.path)}:{lineno}"
            if not r:
                warnings.append(f"{where}: cites {prefix}: {name}, which doesn't exist")
            elif r.kind.cite != prefix:
                warnings.append(f"{where}: cites {prefix}: {name}, which is a {r.kind.label}; cite it as `{r.kind.cite}: {name}`")
            elif r.meta.get("status") == "superseded":
                warnings.append(f"{where}: cites {prefix}: {name}, superseded by {', '.join(r.meta.get('superseded-by') or [])}")
            elif r.meta.get("status") == "retired":
                warnings.append(f"{where}: cites {prefix}: {name}, retired: {retired_as(r.meta)}")
        # The section in the agent file is a copy of this CLI's template, so repos fall behind upgrades.
        marker, marker_file = read_marker(code_repo)
        if marker_file:
            m = re.search(rf"{re.escape(SECTION_HEADER)}.*?{re.escape(SECTION_FOOTER)}\n?", code_repo.read_file(marker_file), re.S)
            if m and m.group(0) != format_section(tooling_url(vcs), marker, hosting_lines(m.group(0))):
                warnings.append(f"{marker_file}: the task workflow section is from an older version (run `sdd init` to refresh it)")
    for name in PROJECT_DOCS:
        status, issues = doc_status(files, name)
        if status == "missing":
            warnings.append(f"no {PROJECT_DOCS[name][0]}: planning sessions won't know the project's {name} (`sdd doc new {name}`)")
        for issue in issues:
            errors.append(f"{proj.doc_path(name)}: {issue}")
    n_adrs = sum(1 for r in records.values() if r.kind is ADR)
    counts = {"tasks": len(tasks), "dependencies": len(g.edges), "adrs": n_adrs, "rules": len(records) - n_adrs,
              "open_questions": sum(1 for q in questions.values() if q.state == "open"), "open_ideas": sum(1 for i in ideas.values() if i.state == "open")}
    return Validation(errors, warnings, counts)
