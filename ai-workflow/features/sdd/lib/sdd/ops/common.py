"""What several operations share: what a change reports, the remote main branch, and worktrees of it."""
import contextlib
import dataclasses
import datetime
import os
import shutil
import tempfile

from ..errors import Error
from ..ports import VcsError
from ..project import REMOTE, Project

# The `sdd` package's directory: lib/sdd of the feature, or of the rendered install.
HERE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


@dataclasses.dataclass(frozen=True)
class Outcome:
    """What an operation that changes the data did."""
    notes: tuple = ()  # what it did, a line each, for whoever ran it
    warnings: tuple = ()
    path: str | None = None  # the file it created or moved
    pr: str | None = None  # the PR it opened, as its URL, or the branch it pushed without one


@contextlib.contextmanager
def noting(notes):
    """Yields `notes` for an operation to add what it did to; an `Error` raised partway carries them as its `notes`, so
    whoever ran it still learns what was done before it failed: a PR opened, a claim merged."""
    try:
        yield notes
    except Error as e:
        e.notes = (*notes,)
        raise


def today():
    return datetime.date.today().isoformat()


def code_top(code_repo):
    """The top level of the repo the command runs in, or None when it runs outside one."""
    try:
        return code_repo.path
    except Error:
        return None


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


def latest_main(repo):
    """The remote main branch, fetched if the remote is within reach."""
    base = default_branch(repo)
    with contextlib.suppress(VcsError):
        repo.fetch(REMOTE, base, retry=False)
    return f"{REMOTE}/{base}"


def on_main(proj, fn):
    """Runs `fn(Project)` on the data root as the remote main branch has it, in a throwaway
    worktree, so a session sees what everyone else merged rather than a checkout that may be
    behind. Local-mode data isn't in git: `fn` runs on the working copy."""
    if proj.mode == "local":
        return fn(proj)
    with throwaway_worktree(proj.repo, latest_main(proj.repo)) as worktree:
        return fn(project_in(proj, worktree))


def text_at(repo, rev, path):
    """A file's text in a commit; empty when the commit doesn't have it."""
    try:
        return repo.read_file(path, rev=rev)
    except FileNotFoundError:
        return ""


def sync_with_main(repo, base, rel):
    """Drops uncommitted changes under `rel` that already match the remote main branch and fast-forwards
    the checkout when nothing else stands in the way. Returns (the paths it kept because they differ, what it did).

    A session that ships its work through a worktree, or pulls a merged file in by hand, leaves the
    checkout with changes identical to main; `stale` then fails although nothing would be lost.
    """
    target = f"{REMOTE}/{base}"
    kept, notes = [], []
    for _, path in repo.changed_files(rel):
        on_main = repo.rev_parse(f"{target}:{path}", check=False)
        if on_main:
            if repo.is_file(path) and repo.hash_object(path) == on_main:
                repo.checkout_paths(target, path)
                notes.append(f"dropped {path}: same as {target}")
                continue
        elif not repo.lexists(path):
            repo.rm_cached(path)
            notes.append(f"dropped {path}: deleted on {target} too")
            continue
        kept.append(path)
        notes.append(f"kept {path}: differs from {target}")
    if not kept:
        branch = repo.symbolic_ref("HEAD")
        if branch != base:
            notes.append(f"on {branch or 'a detached HEAD'}, not {base}: not fast-forwarding")
        else:
            try:
                repo.merge_ff_only(target)
            except VcsError as e:
                notes.append(f"could not fast-forward to {target}:\n{e.detail}")
    return kept, notes
