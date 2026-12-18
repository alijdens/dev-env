"""Changes that go to main as their own PRs: claims, releases, finished tasks in a separate data repo, and shipped plans."""
import contextlib
import datetime
import os
import re
import time

from ..errors import Error, Unreachable, retry_seconds
from ..ports import VcsError
from ..project import STARTABLE, Project, not_ready
from .common import REMOTE, Outcome, code_top, default_branch, noting, project_in, sync_with_main, text_at, throwaway_worktree, today
from .review import pr_number
from .validation import validate

MERGE_WAIT_SECONDS = 30 * 60
MERGE_POLL_SECONDS = 5


def open_pr(host, proj, branch, title, body, mutate, create_pr=True):
    """Applies `mutate(Project, repo)` on top of the remote main branch and opens a PR with it on `host`, the data repo's.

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
        return create_pr_for(host, base, branch, title, body) if create_pr else f"pushed {branch}"


def create_pr_for(host, base, branch, title, body):
    try:
        return host.pr_create(base, branch, title, body)
    except Unreachable:
        raise
    except Error as e:
        raise Error(f"pushed {branch} but opening its PR failed: {e}") from None


def land(host, url, repo, branch=None, wait=None):
    """Asks the host to merge one of sdd's own PRs (a claim, a plan, an answer) and returns once it is on main,
    however the repo lands PRs: at once, once its checks pass, or through a queue. What comes next builds on it."""
    number = pr_number(url)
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


def move_or_lost(proj, path, dest_dir, slug):
    try:
        return proj.move(path, dest_dir)
    except FileNotFoundError:
        raise Error(f"{slug} was moved by someone else meanwhile") from None


def claim_stamp(repo, run_id=None):
    # Unique per claim, so two claim PRs for the same task write different content to the same
    # file and the second one conflicts once the first is merged, instead of merging cleanly.
    who = repo.config_get("user.email") if repo else None
    who_part = f" {who}" if who else ""
    # An orchestrated run's agents claim with its id (`<host>:<run>`), so an orphaned claim can be told from a live one.
    run = (run_id or "").strip()
    run_part = f" run={run}" if run else ""
    return f"{datetime.datetime.now().astimezone().isoformat(timespec='seconds')}{who_part} {os.urandom(3).hex()}{run_part}"


def start(proj, code_repo, data_host, slugs, no_pr=False, merge=False, branch=False, run_id=None):
    """Claims ready tasks: one claim PR against main that moves them to in-progress (local mode: moves them). With `merge`,
    lands it; with `branch`, then creates the task's branch from the remote main in `code_repo`. `run_id` is the
    orchestrated run claiming them, if one is."""
    slugs = list(dict.fromkeys(slugs))
    record = None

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
        stamp = claim_stamp(repo, run_id)
        for slug in slugs:
            dest = move_or_lost(p, tasks[slug].path, os.path.join(p.tasks_dir, "in-progress"), slug)
            p.set_meta(dest, "claimed", stamp)
        if record:
            proj.write(record, stamp)

    if merge and no_pr:
        raise Error("--merge needs the claim PR; drop --no-pr")
    if branch:
        if len(slugs) > 1:
            raise Error("--branch takes a single task")
        if proj.mode == "shared" and not merge:
            raise Error("--branch needs the claim on main first: add --merge, or branch once the claim PR has merged")
        if code_repo.status_porcelain().strip():
            raise Error(f"{code_repo.path} has uncommitted changes; commit or stash them before `--branch` switches branches")
    out = None
    with noting([]) as notes:
        if proj.mode == "local":
            claim(proj, None)
            notes += [f"claimed {slug}" for slug in slugs]
        else:
            if len(slugs) == 1:
                slug = slugs[0]
                claim_branch, title = f"claim/{slug}", f"Claim task {slug}"
                body = (f"Claims task `{slug}` by moving it to in-progress. Merge it before the implementation PR (branch `{slug}`) starts.\n\n"
                        "If it conflicts with main, someone else claimed the task first: close this PR.")
            else:
                listed = ", ".join(f"`{s}`" for s in slugs)
                claim_branch = f"claim/{slugs[0]}-and-{len(slugs) - 1}-more"
                title = f"Claim tasks {', '.join(slugs)}"
                body = (f"Claims tasks {listed} by moving them to in-progress. Merge it before their implementation PRs start.\n\n"
                        "If it conflicts with main, someone else claimed one of the tasks first: close this PR.")
            repo = proj.repo
            record = claim_record(code_repo, proj, claim_branch)
            stamp = proj.read(record).strip() if proj.has(record) else None
            where = own_claim(proj, claim_branch, slugs, stamp) if stamp else None
            if where == "merged":
                notes.append(f"{', '.join(slugs)}: the claim this checkout pushed earlier is on main")
                repo.delete_remote_branch(REMOTE, claim_branch)
            elif where == "pushed":
                found = [] if no_pr else data_host.pr_find(claim_branch)
                out = f"pushed {claim_branch}" if no_pr else found[0] if found else create_pr_for(data_host, default_branch(repo), claim_branch, title, body)
                notes.append(f"{out} (the claim this checkout pushed earlier)")
            else:
                out = open_pr(data_host, proj, claim_branch, title, body, claim, not no_pr)
                notes.append(out)
            if merge and out:
                land(data_host, out, repo, branch=claim_branch)
                notes.append(f"merged {out}")
            if merge or where == "merged":
                with contextlib.suppress(FileNotFoundError):
                    proj.remove(record)
        if branch:
            notes += start_branch(code_repo, slugs[0], proj if proj.mode == "shared" and proj.repo.path == code_repo.path else None)
    return Outcome(tuple(notes), pr=out)


def claim_record(code_repo, proj, branch):
    """Where this checkout keeps the stamp of the claim it pushed on `branch`: its own git dir, one per worktree, so
    `sdd start` run again after a failure (the network, a merge that didn't land) picks up its own claim instead of
    taking it for someone else's."""
    return (code_repo if code_top(code_repo) else proj.repo).git_path(f"sdd-claims/{branch}")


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
    no remote, and returns what it did. A failed fetch is an error, not a reason to branch from a local main that may
    be behind. With `proj` (the data lives in this repo), the base must already carry the claim. A checkout already on
    the task's branch, an earlier attempt's (working.md, step 4), stays on it with its commits."""
    base = default_branch(repo)
    on_it = repo.symbolic_ref("HEAD") == slug
    if not repo.remote_url(REMOTE):
        if on_it:
            return [f"on branch {slug} already, with its commits"]
        repo.switch_create(slug, base)
        return [f"on branch {slug} from {base}"]
    start_at = f"{REMOTE}/{base}"
    claim = os.path.join(os.path.relpath(proj.tasks_dir, repo.path), "in-progress", f"{slug}.md") if proj else None
    for attempt in range(attempts):
        # Parallel fetches of one repo (worktrees share its refs) can fail on a ref lock; a merge that just
        # landed can take a moment to show up. Both are transient.
        failure = None
        try:
            repo.fetch(REMOTE, base)
        except VcsError as e:
            failure = e.detail
        if failure is None and (not claim or repo.cat_file_exists(f"{start_at}:{claim}")):
            break
        if attempt < attempts - 1:
            time.sleep((retry_seconds() or (0,))[0])
    else:
        if failure is not None:
            raise Error(f"could not fetch {start_at}, not branching from a possibly stale {base}:\n{failure}")
        raise Error(f"{start_at} doesn't have the claim ({claim}); is the claim PR merged?")
    if on_it:
        return [f"on branch {slug} already, with its commits: merge {start_at} into it"]
    repo.switch_create(slug, start_at)
    return [f"on branch {slug} from {start_at}"]


def slugify(text, limit=40):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")[:limit].rstrip("-") or "changes"


def validation_failure(vcs, root):
    """What `sdd --dir <root> validate`, run in `vcs`, prints when it fails, else None."""
    try:
        v = validate(Project.open(vcs, root), vcs, None, data_dir=root)
    except Error as e:
        return f"sdd: {e}"
    if not v.errors:
        return None
    return "\n".join([*(f"warning: {w}" for w in v.advisories), *(f"error: {e}" for e in v.errors)]).strip()


def ship(proj, vcs, data_host, title, body=None, branch=None, merge=False, no_pr=False):
    """Ships the uncommitted changes under the data root (a plan, an answer) as one PR against main, from a
    throwaway worktree, so the checkout's branch and other changes stay as they are. With `merge`, merges
    it and drops the now-redundant local changes. `vcs` is where paths in a failed validation are relative to."""
    if proj.mode == "local":
        raise Error("local mode: the data isn't in a git repo, there is nothing to ship")
    if merge and no_pr:
        raise Error("--merge needs the PR; drop --no-pr")
    repo, rel = proj.repo, proj.rel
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
        failure = validation_failure(vcs, p.root)
        if failure is not None:
            raise Error(f"not shipped, `sdd validate` fails on the result:\n{failure}")

    branch = branch or f"ship/{slugify(title)}"
    with noting([]) as notes:
        out = open_pr(data_host, proj, branch, title, body or "", apply, not no_pr)
        notes.append(out)
        if merge:
            land(data_host, out, repo, branch=branch)
            notes.append(f"merged {out}")
            base = default_branch(repo)
            repo.fetch(REMOTE, base)
            notes += sync_with_main(repo, base, rel)[1]
    return Outcome(tuple(notes), pr=out)


def release(proj, data_host, slug, tech_debt=False, bug=False, no_pr=False):
    """Un-claims an in-progress task: a release PR moving it back (local mode: moves it)."""

    def move_back(p, repo):
        t = p.get(slug)
        if t.state != "in-progress":
            raise Error(f"{slug} is {t.state}, not in-progress")
        dest = move_or_lost(p, t.path, os.path.join(p.tasks_dir, "bug" if bug else "tech-debt" if tech_debt else "todo"), slug)
        p.set_meta(dest, "claimed", None)

    if proj.mode == "local":
        move_back(proj, None)
        return Outcome((f"released {slug}",))
    body = f"Releases task `{slug}` so someone else can pick it up."
    out = open_pr(data_host, proj, f"release/{slug}", f"Release task {slug}", body, move_back, not no_pr)
    return Outcome((out,), pr=out)


def done(proj, code_repo, data_host, slug, no_pr=False, merge=False):
    """Moves an in-progress task to done/<today>; in a separate data repo, through a PR there."""

    def finish(p, repo):
        t = p.get(slug)
        if t.state != "in-progress":
            raise Error(f"{slug} is {t.state}, not in-progress")
        return move_or_lost(p, t.path, os.path.join(p.tasks_dir, "done", today()), slug)

    # When the data lives in the code repo, the move rides along in the implementation PR. In a
    # separate data repo it can't, so it becomes its own PR there once the code has merged.
    if proj.mode == "local" or proj.repo.path == code_top(code_repo):
        path = finish(proj, None)
        return Outcome((path,), path=path)
    if merge and no_pr:
        raise Error("--merge needs the PR; drop --no-pr")
    body = f"Marks task `{slug}` done; its implementation PR (branch `{slug}`) has merged."
    branch = f"done/{slug}"
    with noting([]) as notes:
        out = open_pr(data_host, proj, branch, f"Finish task {slug}", body, finish, not no_pr)
        notes.append(out)
        if merge:
            land(data_host, out, proj.repo, branch=branch)
            notes.append(f"merged {out}")
    return Outcome(tuple(notes), pr=out)
