"""Changes to tasks, questions and ideas that stay in the checkout: planning them, and what a session records on them."""
import os

from ..errors import Error
from ..project import IDEA_TEMPLATE, QUESTION_TEMPLATE, STARTABLE, TASK_TEMPLATE, Graph, check_areas, check_dag, check_slug
from .common import Outcome, today
from .planning import link_fields, require_records, user_review_text


def new(proj, slug, title, tech_debt=False, bug=False, areas=(), after=(), arch=(), rule=(), spec=(), uses=(), needs=(), light=False,
        user_review=None):
    """Creates a task in todo, or in tech-debt or bug."""
    check_slug(slug)
    check_areas(areas)
    user_review = None if user_review is None else user_review_text(user_review)
    tasks = proj.tasks()
    if slug in tasks:
        raise Error(f"task {slug} already exists")
    require_records(proj, arch, rule)
    for p in after:
        if p not in tasks:
            raise Error(f"unknown prerequisite: {p}")
    specs = proj.specs()
    for s in [*spec, *uses]:
        if s not in specs:
            raise Error(f"unknown spec: {s}")
    state = "bug" if bug else "tech-debt" if tech_debt else "todo"
    proj.ensure_dirs()
    path = os.path.join(proj.tasks_dir, state, f"{slug}.md")
    proj.write(path, TASK_TEMPLATE.format(title=title, areas=", ".join(areas), after=", ".join(after), **link_fields(arch, rule)))
    for key, value in (("spec", list(spec)), ("uses", list(uses)), ("needs", list(needs)), ("worker", "light" if light else None),
                       ("user-review", user_review)):
        if value:
            proj.set_meta(path, key, value)
    return Outcome((path,), path=path)


def dep(proj, action, task, prereqs):
    """Adds (`action` add) or removes (rm) prerequisites of a task, or of an open idea."""
    tasks = proj.tasks()
    if task not in tasks:
        ideas = proj.ideas()
        if task in ideas:
            return idea_dep(proj, action, ideas[task], task, prereqs, tasks)
    for s in [task, *prereqs]:
        proj.get(s, tasks)
    t = tasks[task]
    if t.state not in STARTABLE:
        # Changing the plan of claimed or finished work behind its owner's back is how two plans
        # for the same task come about; follow-up tasks that depend on it are the way instead.
        raise Error(f"{task} is {t.state}: its prerequisites are fixed; plan follow-up tasks with `--after {task}` instead")
    after = edit_after(list(t.meta.get("after") or []), action, prereqs, task)
    tasks[task] = t._replace(meta={**t.meta, "after": after})
    check_dag(tasks)
    proj.set_meta(t.path, "after", after)
    return Outcome()


def edit_after(current, action, prereqs, slug):
    if action == "add":
        if slug in prereqs:
            raise Error("a task can't depend on itself")
        return current + [p for p in prereqs if p not in current]
    missing = [p for p in prereqs if p not in current]
    if missing:
        raise Error("no such dependencies: " + ", ".join(f"{p} -> {slug}" for p in sorted(missing)))
    return [p for p in current if p not in prereqs]


def idea_dep(proj, action, idea, slug, prereqs, tasks):
    # Ideas only wait on tasks: an idea that needs another one planned first is part of that one.
    if idea.state != "open":
        raise Error(f"idea {slug} is {idea.state}")
    for p in prereqs:
        proj.get(p, tasks)
    proj.set_meta(idea.path, "after", edit_after(list(idea.meta.get("after") or []), action, prereqs, slug))
    return Outcome()


def rm(proj, slug):
    """Deletes a todo, tech-debt or bug task that nothing depends on."""
    tasks = proj.tasks()
    t = proj.get(slug, tasks)
    if t.state not in STARTABLE:
        raise Error(f"only todo/tech-debt/bug tasks can be removed; {slug} is {t.state}")
    deps = Graph.from_tasks(tasks).dependents(slug)
    if deps:
        raise Error(f"{slug} is a prerequisite of: {', '.join(deps)} (remove those dependencies first)")
    waiting = sorted(s for s, i in proj.ideas().items() if slug in (i.meta.get("after") or []))
    if waiting:
        raise Error(f"ideas wait on {slug}: {', '.join(waiting)} (`sdd dep rm <idea> {slug}` first)")
    proj.remove(t.path)
    proj.ensure_dirs()
    return Outcome()


def escalate(proj, slug, round_number):
    """Marks a light task whose review found more than lows: its fix went to the default model. Not committed: the fix worker does."""
    t = proj.get(slug)
    if t.meta.get("worker") != "light":
        raise Error(f"{slug} isn't a light task (`worker: light`): there is nothing to escalate")
    if t.state not in ("in-progress", "done"):
        raise Error(f"{slug} is {t.state}: only a task with a PR is escalated")
    if round_number < 1:
        raise Error("--round is the review's round, from 1")
    if t.meta.get("escalated"):  # the first round stays: the orchestrator may ask again before the mark reaches its checkout
        return Outcome((f"{slug} is already escalated (round {t.meta['escalated']})",))
    proj.set_meta(t.path, "escalated", round_number)
    return Outcome((f"escalated {slug}: round {round_number}",))


def ask(proj, slug, title, task=(), arch=(), rule=(), blocks=()):
    """Records an open question, linked to the tasks and records it concerns."""
    check_slug(slug)
    tasks, questions = proj.tasks(), proj.questions()
    if slug in questions:
        raise Error(f"question {slug} already exists")
    for s in [*task, *blocks]:
        proj.get(s, tasks)
    require_records(proj, arch, rule)
    proj.ensure_dirs()
    path = os.path.join(proj.questions_dir, "open", f"{slug}.md")
    proj.write(path, QUESTION_TEMPLATE.format(title=title, tasks=", ".join(task), blocks=", ".join(blocks), date=today(), **link_fields(arch, rule)))
    return Outcome((path,), path=path)


def defer(proj, slug, until):
    """Hides an open question from the default list until the tasks `until` are done."""
    q = proj.get_question(slug)
    if q.state != "open":
        raise Error(f"question {slug} is {q.state}, not open")
    tasks = proj.tasks()
    for s in until:
        proj.get(s, tasks)
    proj.set_meta(q.path, "revisit", list(until))
    return Outcome((f"deferred {slug} until {', '.join(until)} are done",))


def answer(proj, slug):
    """Moves a question whose `## Answer` is written to answered."""
    q = proj.get_question(slug)
    if q.state != "open":
        raise Error(f"question {slug} is already answered")
    if not proj.sections(q.path).get("Answer"):
        raise Error(f"{q.path}: write the answer under `## Answer` first")
    proj.set_meta(q.path, "answered", today())
    path = proj.move(q.path, os.path.join(proj.questions_dir, "answered"))
    return Outcome((path,), path=path)


def idea(proj, slug, title, areas=(), after=(), task=(), arch=(), rule=()):
    """Records an idea for a later planning session."""
    check_slug(slug)
    check_areas(areas)
    tasks = proj.tasks()
    if slug in proj.ideas():
        raise Error(f"idea {slug} already exists")
    for s in [*after, *task]:
        proj.get(s, tasks)
    require_records(proj, arch, rule)
    proj.ensure_dirs()
    path = os.path.join(proj.ideas_dir, "open", f"{slug}.md")
    proj.write(path, IDEA_TEMPLATE.format(title=title, areas=", ".join(areas), after=", ".join(after), tasks=", ".join(task), date=today(),
                                          **link_fields(arch, rule)))
    return Outcome((path,), path=path)


def close_idea(proj, slug, into=()):
    """Closes an idea once planning turned it into tasks and ADRs (`into`) or dropped it; either way the
    Outcome says what happened, so the idea isn't raised again as new."""
    i = proj.ideas().get(slug)
    if not i:
        raise Error(f"unknown idea: {slug}")
    if i.state != "open":
        raise Error(f"idea {slug} is already closed")
    known = set(proj.tasks()) | set(proj.all_records()) | set(proj.specs())
    for x in into:
        if x not in known:
            raise Error(f"unknown task, architecture decision, business rule or spec: {x}")
    if not proj.sections(i.path).get("Outcome"):
        raise Error(f"{i.path}: write what became of it under `## Outcome` first")
    proj.set_meta(i.path, "closed", today())
    if into:
        proj.set_meta(i.path, "into", list(into))
    path = proj.move(i.path, os.path.join(proj.ideas_dir, "closed"))
    return Outcome((path,), path=path)
