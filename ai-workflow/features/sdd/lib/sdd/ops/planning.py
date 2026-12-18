"""Changes to ADRs, business rules and specs, and to the links between them and the tasks, questions and ideas."""
import os
import re
import urllib.parse

from ..errors import Error
from ..project import (ADR, FRONTMATTER_RE, LIVE_STATUSES, RECORD_RE, RULE, SPEC_TEMPLATE, COMPONENT_SPEC_SECTIONS, FEATURE_SPEC_SECTIONS,
                       check_areas, check_slug, drop_links, try_toplevel, without_code)
from .common import Outcome, today


def require_records(proj, arch=(), rule=()):
    """Fails on an `--arch`/`--rule` name that isn't a record of that kind."""
    for kind, names in ((ADR, arch), (RULE, rule)):
        known = proj.records(kind)
        for name in names:
            if name not in known:
                raise Error(f"unknown {kind.label}: {name}")


def link_fields(arch, rule):
    return {ADR.link: ", ".join(arch), RULE.link: ", ".join(rule)}


def amended_warning(records, old, amended_by):
    live = [x for x in amended_by if x not in records or records[x].meta.get("status") in LIVE_STATUSES]
    return (f"warning: {old} now has {len(live)} amendments: a decision split over several records is read with all of them; "
            f"when this change refines {old}, restate {old} in place instead (planning.md, \"Changing a record\")")


def create_record(proj, kind, slug, title, areas=(), supersedes=(), amends=()):
    """Creates an ADR or a business rule (`kind`), and points the records it amends or supersedes at it."""
    check_slug(slug)
    check_areas(areas)
    for name, r in proj.all_records().items():
        m = RECORD_RE.match(name + ".md")
        if m and m.group(2) == slug:
            raise Error(f"{r.kind.label} with slug {slug} already exists: {name}")
    records = proj.records(kind)
    name = f"{today()}-{slug}"
    olds = {"supersedes": supersedes, "amends": amends}
    for key, back in (("supersedes", "superseded-by"), ("amends", "amended-by")):
        for old in olds[key]:
            if old not in records:
                raise Error(f"unknown {kind.label}: {old}")
            if records[old].legacy:
                raise Error(f"{records[old].path} has no frontmatter to record `{back}` in")
    path = os.path.join(proj.root, kind.dir, f"{name}.md")
    proj.write(path, kind.template.format(title=title, date=today(), areas=", ".join(areas), supersedes=", ".join(supersedes),
                                          amends=", ".join(amends)))
    warnings = []
    # The old record's body stays as written; only its frontmatter points forward.
    for key, back in (("supersedes", "superseded-by"), ("amends", "amended-by")):
        for old in olds[key]:
            current = records[old].meta.get(back) or []
            updated = current + [name] if name not in current else current
            proj.set_meta(records[old].path, back, updated)
            if key == "supersedes" and records[old].meta.get("status") != "superseded":
                proj.set_meta(records[old].path, "status", "superseded")
            if key == "amends":
                warnings.append(amended_warning(records, old, updated))
    return Outcome((path,), tuple(warnings), path=path)


def accept(proj, names):
    """Marks proposed ADRs and business rules accepted once the plan is agreed; from then on `validate` flags changes to
    their body, which the user agrees to."""
    records = proj.all_records()
    for name in names:
        a = records.get(name)
        if not a:
            raise Error(f"unknown architecture decision or business rule: {name}")
        if a.legacy:
            raise Error(f"{a.path} has no frontmatter to record the status in")
        if a.meta.get("status") != "proposed":
            raise Error(f"{name} is {a.meta.get('status')}, not proposed")
    notes = []
    for name in names:
        proj.set_meta(records[name].path, "status", "accepted")
        notes.append(f"accepted {name}")
    return Outcome(tuple(notes))


def retire(proj, names, into=(), delete=False):
    """Takes ADRs and business rules that recorded a detail, not a decision, out of force; the record stays as history
    and points at the specs that describe the detail now. With `delete`, one that adds nothing is removed instead,
    and unlinked from what is still live."""
    records, specs = proj.all_records(), proj.specs()
    for x in into:
        if x not in specs:
            raise Error(f"unknown spec: {x}")
    for name in names:
        a = records.get(name)
        if not a:
            raise Error(f"unknown architecture decision or business rule: {name}")
        if delete:
            continue
        if a.legacy:
            raise Error(f"{a.path} has no frontmatter to record the status in")
        if a.meta.get("status") not in LIVE_STATUSES:
            raise Error(f"{name} is {a.meta.get('status')}, not in force")
    if delete:
        return Outcome(tuple(delete_records(proj, records, set(names))))
    notes = []
    for name in names:
        proj.set_meta(records[name].path, "status", "retired")
        if into:
            proj.set_meta(records[name].path, "into", list(into))
        notes.append(f"retired {name}")
    return Outcome(tuple(notes))


def delete_records(proj, records, names):
    """Deletes the records `names` and their links from live tasks, specs, open questions and ideas and from the other
    records, and returns what it did. Done tasks, answered questions and closed ideas keep the names as history."""
    notes = []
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
        notes.append(f"rewrote links to {', '.join(sorted(dropped))} in {path}")
    for item, keys in links:
        removed = []
        for key in keys:
            current = item.meta.get(key) or []
            if names & set(current):
                proj.set_meta(item.path, key, [x for x in current if x not in names])
                removed += [x for x in current if x in names and x not in removed]
        if removed:
            notes.append(f"unlinked {', '.join(removed)} from {item.path}")
        if item.meta.get("status") == "superseded" and set(item.meta.get("superseded-by") or []) <= names and item.meta.get("superseded-by"):
            notes.append(f"{item.path}: superseded with no successor left, so it is no longer in force")
    for name in sorted(names):
        proj.remove(records[name].path)
        notes.append(f"deleted {records[name].path}")
    if try_toplevel(proj.vcs):
        files = " ".join(f"-e {os.path.basename(records[n].path)}" for n in sorted(names))
        notes.append(f"note: files outside the data root (a README, code) are not rewritten; `git grep -nF {files}` finds what still links to them")
    return notes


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


def link(proj, slug, as_=None, arch=(), rule=(), spec=(), uses=(), task=(), blocks=(), areas=(), amends=(), supersedes=()):
    """Adds links to a task, question, idea or spec, or amends/supersedes links to an ADR or business rule, in any
    state: a missing link is a fact about history, not a re-plan, and the alternative is editing frontmatter by hand."""
    tasks = proj.tasks()
    files = {"task": tasks, "question": proj.questions(), "idea": proj.ideas(), "spec": proj.specs(),
             "adr": proj.records(ADR), "rule": proj.records(RULE)}
    links = {"arch": arch, "rule": rule, "spec": spec, "uses": uses, "task": task, "blocks": blocks, "areas": areas, "amends": amends,
             "supersedes": supersedes}
    kinds = [k for k, items in files.items() if slug in items]
    if as_ and as_ not in kinds:
        raise Error(f"unknown {as_}: {slug}")
    if not kinds:
        raise Error(f"unknown task, question, idea, spec, architecture decision or business rule: {slug}")
    if len(kinds) > 1 and not as_:
        raise Error(f"{slug} is both a {' and a '.join(kinds)}; pass --as {'|'.join(kinds)}")
    kind = as_ or kinds[0]
    allowed = LINKS[kind]
    given = [k for k, v in links.items() if v]
    if not given:
        raise Error("nothing to link")
    for k in given:
        if k not in allowed:
            article = "an" if kind[0] in "aeiou" else "a"
            raise Error(f"--{k} doesn't apply to {article} {kind}; {article} {kind} takes {', '.join('--' + x for x in allowed)}")
    check_areas(areas)
    require_records(proj, arch, rule)
    for x in [*spec, *uses]:
        if x not in files["spec"]:
            raise Error(f"unknown spec: {x}")
    for x in [*task, *blocks]:
        proj.get(x, tasks)
    item = files[kind][slug]
    if kind not in ("adr", "rule"):
        for k in given:
            add_links(proj, item.path, item.meta, LINK_KEYS[k], links[k])
        return Outcome()
    if item.legacy:
        raise Error(f"{item.path} has no frontmatter to record links in")
    records = files[kind]
    warnings = []
    for key, back in (("supersedes", "superseded-by"), ("amends", "amended-by")):
        olds = links[key]
        if slug in olds:
            raise Error(f"{slug} can't {key[:-1]} itself")
        for old in olds:
            if old not in records:
                raise Error(f"unknown {item.kind.label}: {old}")
            if records[old].legacy:
                raise Error(f"{records[old].path} has no frontmatter to record `{back}` in")
        add_links(proj, item.path, item.meta, key, olds)
        for old in olds:
            add_links(proj, records[old].path, records[old].meta, back, [slug])
            if key == "supersedes" and records[old].meta.get("status") != "superseded":
                proj.set_meta(records[old].path, "status", "superseded")
            if key == "amends":
                current = records[old].meta.get(back) or []
                warnings.append(amended_warning(records, old, current + [slug] if slug not in current else current))
    return Outcome(warnings=tuple(warnings))


def unlink(proj, slug, amends):
    """Removes `amends` relations from an ADR or business rule that turned out to be a separate decision, on both sides."""
    records = proj.all_records()
    for name in [slug, *amends]:
        if name not in records:
            raise Error(f"unknown architecture decision or business rule: {name}")
        if records[name].legacy:
            raise Error(f"{records[name].path} has no frontmatter to record links in")
    r = records[slug]
    for old in amends:
        if old not in (r.meta.get("amends") or []):
            raise Error(f"{slug} doesn't amend {old}")
    proj.set_meta(r.path, "amends", [x for x in r.meta.get("amends") or [] if x not in amends])
    notes = []
    for old in amends:
        proj.set_meta(records[old].path, "amended-by", [x for x in records[old].meta.get("amended-by") or [] if x != slug])
        notes.append(f"{slug} no longer amends {old}")
    return Outcome(tuple(notes))


SET_KINDS = {"adr": "an architecture decision", "rule": "a business rule", "spec": "a spec", "task": "a task"}
CLEAR = object()  # `sdd set --user-review` with no text; an empty text is refused instead


def user_review_text(text):
    text = text.strip()
    if not text:
        raise Error("--user-review needs a text: what the user checks")
    # Frontmatter is read with splitlines(), which also breaks on \f, \x85, U+2028 and the like.
    if len(text.splitlines()) > 1:
        raise Error("--user-review can't contain a newline")
    return text


def set_fields(proj, name, as_=None, title=None, areas=None, user_review=None):
    """Sets the title or areas of an ADR, business rule or spec, or the areas or user review of a task: frontmatter
    nobody is meant to edit by hand. `areas` None leaves them, empty clears them; `user_review` CLEAR removes it."""
    if title is None and areas is None and user_review is None:
        raise Error("nothing to set: give --title, --areas or --user-review")
    if title is not None and user_review is not None:
        raise Error("--title and --user-review never apply to the same thing: a title is a record's or a spec's, a user review a task's")
    title = None if title is None else title.strip()
    if title == "":
        raise Error("--title can't be empty")
    if title and ("\n" in title or "\r" in title):
        raise Error("--title can't contain a newline")
    user_review = user_review if user_review is None or user_review is CLEAR else user_review_text(user_review)
    check_areas(areas or [])
    record = proj.all_records().get(name)
    found = {kind: x for kind, x in ((record and record.kind.name, record), ("spec", proj.specs().get(name)),
                                     ("task", proj.tasks().get(name))) if x}
    if as_ and as_ not in found:
        raise Error(f"unknown {as_}: {name}")
    if not found:
        raise Error(f"unknown architecture decision, business rule, spec or task: {name}")
    # A title is never a task's and a user review only a task's, so a name shared with a task isn't ambiguous for them.
    if title is not None and len(found) > 1 and not as_:
        found.pop("task", None)
    if user_review is not None and "task" in found and not as_:
        found = {"task": found["task"]}
    if len(found) > 1 and not as_:
        raise Error(f"{name} is both {' and '.join(SET_KINDS[k] for k in found)}; pass --as {'|'.join(found)}")
    kind = as_ or next(iter(found))
    item = found[kind]
    if kind == "task" and title is not None:
        raise Error("--title doesn't apply to a task; a task takes --areas or --user-review")
    if kind != "task" and user_review is not None:
        raise Error(f"--user-review applies only to a task; {name} is {SET_KINDS[kind]}")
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
    if areas is not None:
        proj.set_meta(item.path, "areas", list(areas))
    if user_review is not None:
        proj.set_meta(item.path, "user-review", None if user_review is CLEAR else user_review)
    return Outcome((f"updated {name}{note}",))


def spec(proj, slug, title, areas=(), arch=(), rule=(), feature=False):
    check_slug(slug)
    check_areas(areas)
    if slug in proj.specs():
        raise Error(f"spec {slug} already exists")
    require_records(proj, arch, rule)
    path = os.path.join(proj.root, "specs", f"{slug}.md")
    proj.write(path, SPEC_TEMPLATE.format(title=title, areas=", ".join(areas), **link_fields(arch, rule))
               + (FEATURE_SPEC_SECTIONS if feature else COMPONENT_SPEC_SECTIONS))
    return Outcome((path,), path=path)
