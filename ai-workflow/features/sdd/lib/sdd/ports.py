"""The boundaries sdd reaches version control, the data's files and the hosting service through, and their real adapters.

Everything else in the package goes through a `Vcs` and a `Host`, so in-memory ones can stand in for git and GitHub
(adr: 2026-12-17-ports-and-dst-for-sdd-testing). Only this module runs `git` or `gh`.
"""
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Protocol, runtime_checkable

from .errors import REF_LOCK_RE, Error, Unreachable, on_network, retry_seconds


class VcsError(Error):
    """A version control command that failed; `detail` is what it printed, without the command."""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail


@runtime_checkable
class Vcs(Protocol):
    """Version control and the files under it, seen from `path`. Relative paths are relative to `path`, except next to a
    `rev`, where they are relative to the repo's top level, as git names them. A method that can fail raises `VcsError`,
    and one that reaches the remote `Unreachable` when it stays out of reach, unless it says otherwise."""

    path: str

    def for_path(self, path) -> "Vcs":
        """The same version control seen from another directory: a worktree, a separate data repo, the tooling's."""

    # Files: of the working tree, or of a commit with `rev`.

    def exists(self, path) -> bool: ...
    def lexists(self, path) -> bool:
        """Like `exists`, but true for a symlink whose target is gone."""
    def is_file(self, path) -> bool: ...
    def is_dir(self, path) -> bool: ...
    def read_file(self, path, rev=None) -> str:
        """Raises FileNotFoundError when it isn't there."""
    def list_files(self, *prefixes, rev=None) -> list[str]:
        """The files under each prefix, recursively, named from the prefix as given. One that isn't there has none."""
    def batch_read_blobs(self, rev, paths) -> dict[str, str]:
        """The text of each of `paths` that `rev` has, in one call and without a worktree."""
    def write_file(self, path, text) -> None:
        """Creates the directories it needs."""
    def copy_file(self, src, dst) -> None:
        """Byte for byte, with its mode."""
    def move_file(self, src, dst) -> None:
        """Raises FileNotFoundError when `src` isn't there."""
    def remove_file(self, path) -> None: ...
    def make_dir(self, path) -> None: ...

    # The repo.

    def toplevel(self) -> str:
        """Raises `Error` outside a repo."""
    def git_path(self, name) -> str:
        """Where `name` lives in this worktree's own git directory."""
    def local_config(self, key) -> "str | None":
        """From the clone's own config alone."""
    def set_local_config(self, key, value) -> None: ...
    def config_get(self, key) -> "str | None": ...
    def remote_url(self, remote) -> "str | None": ...
    def remote_head(self, remote) -> "str | None":
        """The default branch, asked of the remote; None too when it can't say."""

    # Revisions.

    def symbolic_ref(self, ref) -> "str | None":
        """The short name of the ref `ref` points at."""
    def rev_parse(self, rev, check=True) -> "str | None":
        """Without `check`, None for what doesn't name an object."""
    def cat_file_exists(self, rev) -> bool: ...
    def merge_base_is_ancestor(self, ancestor, rev) -> bool:
        """False too when either is unknown."""
    def rev_list(self, revs, first_parent=False) -> list[str]: ...
    def rev_list_count(self, revs, path) -> int: ...
    def parents(self, commit) -> list[str]: ...
    def merge_tree(self, ours, theirs) -> "tuple[str | None, list[str]]":
        """The tree git merges the two to on its own, and the paths in conflict; no tree when git can't tell."""
    def hash_object(self, path) -> str: ...
    def diff_numstat(self, old, new) -> list[tuple[str, str, str]]:
        """(added, deleted, path) per file, a rename as a delete plus an add; "-" for a binary file's counts."""
    def diff_names(self, old, new, *pathspecs, added=False, renames=False, quoted=False) -> list[str]:
        """`added`: only the files that are new. `renames`: a renamed file isn't. `quoted`: unusual names as git prints them."""
    def check_attr(self, attr, paths, source) -> "dict[str, str] | None":
        """The attribute of each path as the commit `source` has it; None when git can't read a commit's."""
    def grep(self, pattern, *pathspecs) -> list[tuple[str, int, str]]:
        """(path, line number, line) of the text files matching an extended regex, untracked ones included, ignored ones not."""
    def status_porcelain(self, path=None) -> str: ...
    def changed_files(self, path) -> list[tuple[str, str]]:
        """Uncommitted changes under `path` as (status, path), one per file, a rename as a delete plus an add."""

    # Changes to the repo.

    def fetch(self, remote, *refs, retry=True) -> None:
        """Without `retry`, one attempt, whose failure is a plain `VcsError` whatever its cause."""
    def push(self, remote, refspec) -> None: ...
    def delete_remote_branch(self, remote, branch) -> None:
        """Best effort: one that is gone already, or a remote out of reach, is no failure."""
    def worktree_add(self, path, rev) -> None:
        """Detached."""
    def worktree_remove(self, path) -> None:
        """Best effort, whatever the worktree holds."""
    def commit_all(self, message, path) -> None:
        """Commits every change under `path`."""
    def checkout_paths(self, rev, *paths) -> None: ...
    def rm_cached(self, path) -> None:
        """Best effort."""
    def merge_ff_only(self, rev) -> None: ...
    def switch_create(self, branch, start) -> None: ...


class GitVcs:
    """The `git` command and the filesystem."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._toplevel = self._common_dir = None  # asked of git once: almost every command needs them, several times

    def for_path(self, path):
        other = GitVcs(self._at(path))
        if other.path in (self.path, self._toplevel):
            other._toplevel, other._common_dir = self._toplevel, self._common_dir
        return other

    def _at(self, path):
        return os.path.join(self.path, path)

    def _run(self, *args):
        return subprocess.run(["git", *args], cwd=self.path, capture_output=True, text=True)

    def _checked(self, args, r):
        if r.returncode != 0:
            raise VcsError(f"git {' '.join(args)} failed:\n{r.stderr.strip()}", r.stderr.strip())
        return r.stdout

    def _git(self, *args):
        return self._checked(args, self._run(*args))

    def _try(self, *args):
        """What a query printed, stripped; None when it failed or printed nothing."""
        r = self._run(*args)
        return (r.stdout.strip() or None) if r.returncode == 0 else None

    def _net(self, *args, passing=None):
        return self._checked(args, on_network(f"git {args[0]}", lambda: self._run(*args), passing))

    def exists(self, path):
        return os.path.exists(self._at(path))

    def lexists(self, path):
        return os.path.lexists(self._at(path))

    def is_file(self, path):
        return os.path.isfile(self._at(path))

    def is_dir(self, path):
        return os.path.isdir(self._at(path))

    def read_file(self, path, rev=None):
        if rev is not None:
            r = self._run("show", f"{rev}:{path}")
            if r.returncode != 0:
                raise FileNotFoundError(f"{rev}:{path}")
            return r.stdout
        with open(self._at(path)) as f:
            return f.read()

    def list_files(self, *prefixes, rev=None):
        if rev is not None:
            return [p for p in self._git("ls-tree", "-r", "-z", "--name-only", rev, "--", *prefixes).split("\0") if p]
        found = []
        for prefix in prefixes:
            if os.path.isfile(self._at(prefix)):
                found.append(prefix)
            for top, dirs, files in os.walk(self._at(prefix)):
                dirs.sort()
                under = os.path.normpath(os.path.join(prefix, os.path.relpath(top, self._at(prefix))))
                found += [os.path.join(under, f) for f in sorted(files)]
        return found

    def batch_read_blobs(self, rev, paths):
        paths = list(paths)
        if not paths:
            return {}
        # Bytes: the sizes in the stream count them, not characters.
        r = subprocess.run(["git", "cat-file", "--batch"], cwd=self.path, capture_output=True, input="".join(f"{rev}:{p}\n" for p in paths).encode())
        if r.returncode != 0:
            raise VcsError(f"git cat-file failed:\n{r.stderr.decode().strip()}", r.stderr.decode().strip())
        texts, out, i = {}, r.stdout, 0
        for p in paths:  # each object is "<sha> blob <size>\n<size bytes>\n", or "<name> missing\n"
            header_end = out.index(b"\n", i)
            header = out[i:header_end]
            i = header_end + 1
            if header.endswith(b" missing"):
                continue
            size = int(header.split()[2])
            # Line endings as `read_file` gives them, so the two compare equal.
            texts[p] = out[i:i + size].decode().replace("\r\n", "\n").replace("\r", "\n")
            i += size + 1
        return texts

    def write_file(self, path, text):
        os.makedirs(os.path.dirname(self._at(path)), exist_ok=True)
        with open(self._at(path), "w") as f:
            f.write(text)

    def copy_file(self, src, dst):
        os.makedirs(os.path.dirname(self._at(dst)), exist_ok=True)
        shutil.copy2(self._at(src), self._at(dst))

    def move_file(self, src, dst):
        os.makedirs(os.path.dirname(self._at(dst)), exist_ok=True)
        os.rename(self._at(src), self._at(dst))

    def remove_file(self, path):
        os.remove(self._at(path))

    def make_dir(self, path):
        os.makedirs(self._at(path), exist_ok=True)

    def toplevel(self):
        if self._toplevel is None:
            r = self._run("rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
            if r.returncode != 0:
                raise Error(f"not inside a git repository: {self.path}")
            self._toplevel, self._common_dir = r.stdout.splitlines()
        return self._toplevel

    def git_path(self, name):
        return self._git("rev-parse", "--path-format=absolute", "--git-path", name).strip()

    def local_config(self, key):
        # `--local` reads this one file and follows no includes, so without the key's section in it there is nothing to
        # ask: that spares every command in a shared-mode repo a process.
        if self._common_dir:
            with contextlib.suppress(OSError), open(os.path.join(self._common_dir, "config"), errors="replace") as f:
                if key.split(".")[0].lower() not in f.read().lower():
                    return None
        return self._try("config", "--local", "--get", key)

    def set_local_config(self, key, value):
        self._git("config", "--local", key, value)

    def config_get(self, key):
        return self._try("config", key)

    def remote_url(self, remote):
        return self._try("remote", "get-url", remote)

    def remote_head(self, remote):
        m = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", self._run("ls-remote", "--symref", remote, "HEAD").stdout, re.M)
        return m.group(1) if m else None

    def symbolic_ref(self, ref):
        return self._try("symbolic-ref", "--short", "-q", ref)

    def rev_parse(self, rev, check=True):
        args = ("rev-parse", "--verify", "-q", rev)
        return self._git(*args).strip() if check else self._try(*args)

    def cat_file_exists(self, rev):
        return self._run("cat-file", "-e", rev).returncode == 0

    def merge_base_is_ancestor(self, ancestor, rev):
        return self._run("merge-base", "--is-ancestor", ancestor, rev).returncode == 0

    def rev_list(self, revs, first_parent=False):
        return self._git("rev-list", *(["--first-parent"] if first_parent else []), revs).split()

    def rev_list_count(self, revs, path):
        return int(self._git("rev-list", "--count", revs, "--", path).strip() or 0)

    def parents(self, commit):
        return self._git("rev-list", "--parents", "-n", "1", commit).split()[1:]

    def merge_tree(self, ours, theirs):
        r = self._run("merge-tree", "--write-tree", "--no-messages", "--name-only", "-z", ours, theirs)  # git 2.38 on
        if r.returncode not in (0, 1):
            return None, []
        tree, *conflicts = [x for x in r.stdout.split("\0") if x] or [None]
        return tree, conflicts

    def hash_object(self, path):
        return self._git("hash-object", "--", path).strip()

    def diff_numstat(self, old, new):
        entries = self._git("diff", "--no-renames", "--numstat", "-z", old, new).split("\0")
        return [tuple(e.split("\t", 2)) for e in entries if e]

    def diff_names(self, old, new, *pathspecs, added=False, renames=False, quoted=False):
        out = self._git("diff", "--name-only", *([] if renames else ["--no-renames"]), *(["--diff-filter=A"] if added else []),
                        *([] if quoted else ["-z"]), old, new, *(["--", *pathspecs] if pathspecs else []))
        return [p for p in (out.splitlines() if quoted else out.split("\0")) if p]

    def check_attr(self, attr, paths, source):
        r = self._run("check-attr", "-z", f"--source={source}", attr, "--", *paths)
        if r.returncode != 0:
            return None  # git before 2.40 has no --source
        fields = r.stdout.split("\0")
        return {fields[i]: fields[i + 2] for i in range(0, len(fields) - 2, 3)}

    def grep(self, pattern, *pathspecs):
        r = self._run("-c", "core.quotePath=false", "grep", "-n", "-I", "-E", "--untracked", pattern, "--", *pathspecs)
        if r.returncode > 1:  # 1 is no match
            raise VcsError(f"git grep failed:\n{r.stderr.strip()}", r.stderr.strip())
        matches = (re.match(r"^(.*?):(\d+):(.*)$", line) for line in r.stdout.splitlines())
        return [(m.group(1), int(m.group(2)), m.group(3)) for m in matches if m]

    def status_porcelain(self, path=None):
        return self._git("status", "--porcelain", *(["--", path] if path is not None else []))

    def changed_files(self, path):
        out = self._git("status", "--porcelain=v1", "-uall", "--no-renames", "-z", "--", path)
        return [(e[:2], e[3:]) for e in out.split("\0") if e]

    def fetch(self, remote, *refs, retry=True):
        args = ("fetch", "-q", remote, *refs)
        if retry:
            self._net(*args, passing=REF_LOCK_RE)
        else:
            self._git(*args)

    def push(self, remote, refspec):
        # Only the network is tried again: a push the remote turns back over a ref lost a race for it (a claim), and
        # trying again can't win it.
        self._net("push", remote, refspec)

    def delete_remote_branch(self, remote, branch):
        self._run("push", "-q", remote, "--delete", branch)

    def worktree_add(self, path, rev):
        self._git("worktree", "add", "--detach", "-q", path, rev)

    def worktree_remove(self, path):
        self._run("worktree", "remove", "--force", path)

    def commit_all(self, message, path):
        self._git("add", "-A", "--", path)
        self._git("commit", "-m", message)

    def checkout_paths(self, rev, *paths):
        self._git("checkout", rev, "--", *paths)

    def rm_cached(self, path):
        self._run("rm", "-q", "--cached", "--", path)

    def merge_ff_only(self, rev):
        self._git("merge", "--ff-only", "-q", rev)

    def switch_create(self, branch, start):
        self._git("switch", "-q", "-c", branch, start)


# --- the hosting service -------------------------------------------------------------------

# The first word `pr_state` gives (hosting.md).
PR_STATES = ("open", "waiting", "merged", "closed", "conflict", "behind", "failed")


@runtime_checkable
class Host(Protocol):
    """The hosting service of one repo (hosting.md). A `pr` is a number, or whatever else the service takes for one."""

    def pr_create(self, base, head, title, body) -> str:
        """The new PR's URL."""
    def pr_find(self, branch) -> list[int]:
        """The open PRs whose head is `branch`."""
    def pr_body(self, pr) -> str: ...
    def pr_state(self, pr) -> str:
        """One of `PR_STATES`; `failed` is followed by the names of the checks."""
    def pr_merge(self, pr, head=None) -> None:
        """Only while the PR's head is still `head`, when given."""
    def pr_cancel_merge(self, pr) -> None: ...
    def pr_ready(self, pr) -> None: ...
    def pr_approve(self, pr) -> None: ...
    def comment_post(self, pr, body) -> int:
        """The new comment's id."""
    def comment_list(self, pr) -> list[dict]:
        """{id, body} of each comment, oldest first."""
    def comment_get(self, pr, comment_id) -> dict:
        """{id, body}."""


@contextlib.contextmanager
def _as_file(text):
    """A file holding `text` exactly as given, bytes that aren't UTF-8 included (`surrogateescape`), for gh to read."""
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(text)
    try:
        yield f.name
    finally:
        os.remove(f.name)


class GitHubHost:
    """GitHub through the `gh` command, run in a checkout of the repo."""

    FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}

    def __init__(self, path, merge_method="squash", auto_merge=False):
        self.path = path
        self.merge_method = merge_method
        self.auto_merge = auto_merge

    def _gh(self, *args):
        args = [str(a) for a in args]
        try:
            r = on_network(f"gh {args[0]}", lambda: subprocess.run(["gh", *args], cwd=self.path, stdin=subprocess.DEVNULL, capture_output=True, text=True))
        except FileNotFoundError:
            raise Error("`gh` not found: the GitHub host goes through the GitHub CLI") from None
        if r.returncode != 0:
            raise Error(f"`gh {' '.join(args)}` failed:\n{r.stderr.strip()}")
        return r.stdout

    def pr_create(self, base, head, title, body):
        with _as_file(body) as path:
            return self._gh("pr", "create", "--base", base, "--head", head, "--title", title, "--body-file", path).strip().splitlines()[-1]

    def pr_find(self, branch):
        return [p["number"] for p in json.loads(self._gh("pr", "list", "--head", branch, "--state", "open", "--json", "number"))]

    def pr_body(self, pr):
        return self._gh("pr", "view", pr, "--json", "body", "--jq", ".body").removesuffix("\n")

    def pr_state(self, pr):
        d = json.loads(self._gh("pr", "view", pr, "--json", "state,mergeable,mergeStateStatus,autoMergeRequest,statusCheckRollup"))
        if d["state"] in ("MERGED", "CLOSED"):
            return d["state"].lower()
        status = d.get("mergeStateStatus")
        if d.get("mergeable") == "CONFLICTING" or status == "DIRTY":
            return "conflict"
        failed = [c.get("name") or c.get("context") or "?" for c in d.get("statusCheckRollup") or []
                  if (c.get("conclusion") or c.get("state") or "").upper() in self.FAILED]
        # BLOCKED with a failed check: a required one failed. A failed check that isn't required leaves it mergeable.
        if failed and status == "BLOCKED":
            return f"failed {', '.join(failed)}"
        if status == "BEHIND":
            return "behind"
        return "waiting" if d.get("autoMergeRequest") else "open"

    def pr_merge(self, pr, head=None):
        args = ["pr", "merge", pr, f"--{self.merge_method}", *(["--auto"] if self.auto_merge else []), *(["--match-head-commit", head] if head else [])]
        # GitHub computes mergeability after the PR opens, so a merge right after it can be refused for a few seconds,
        # while the PR still reads as open; one that conflicts or failed a check won't merge by waiting.
        for attempt in range(3):
            try:
                self._gh(*args)
                return
            except Unreachable:
                raise
            except Error:
                if attempt == 2 or self.pr_state(pr) != "open":
                    raise
                time.sleep(retry_seconds()[0])

    def pr_cancel_merge(self, pr):
        self._gh("pr", "merge", pr, "--disable-auto")

    def pr_ready(self, pr):
        self._gh("pr", "ready", pr)

    def pr_approve(self, pr):
        self._gh("pr", "review", pr, "--approve")

    def comment_post(self, pr, body):
        with _as_file(body) as path:
            return int(self._gh("api", f"repos/{{owner}}/{{repo}}/issues/{pr}/comments", "-F", f"body=@{path}", "--jq", ".id"))

    def comment_list(self, pr):
        text, comments, decoder = self._gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/issues/{pr}/comments").strip(), [], json.JSONDecoder()
        while text:  # --paginate prints one JSON array per page, back to back
            page, end = decoder.raw_decode(text)
            comments += page
            text = text[end:].lstrip()
        return [{"id": c["id"], "body": c.get("body") or ""} for c in comments]

    def comment_get(self, pr, comment_id):
        return {"id": comment_id, "body": self._gh("api", f"repos/{{owner}}/{{repo}}/issues/comments/{comment_id}", "--jq", ".body").removesuffix("\n")}


# The hosting services the workflow works with: `sdd-host: <name>` picks one. A new host is a class like GitHubHost.
HOSTS = {"github": GitHubHost}
