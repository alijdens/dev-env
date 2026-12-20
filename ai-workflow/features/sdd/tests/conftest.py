"""The backend sdd's tests run against (adr: 2026-12-17-ports-and-dst-for-sdd-testing): in memory (`FakeVcs`, `FakeHost`,
`MemoryStore`) by default, real `git` and files (`GitVcs`, `FileStore`) with `--real-vcs` or `SDD_TEST_VCS=git`, where the
tests marked `fake_only` (those that need the fakes' fault injection) are skipped.

`backend` is the selected one; `make_backend(kind)` makes either, for the tests that hold both to the same behavior.
"""
import fnmatch
import os
import shutil
import subprocess

import pytest

import fakes
from sdd.ports import FileRuns, FileStore, GitVcs

# Fast, and blind to the machine's configuration. In the environment: `-c` arguments would move the subcommand that the
# tests' `git` wrappers find in $1. The identity is in the environment too, so the config holds only these two.
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "2",
           "GIT_CONFIG_KEY_0": "gc.auto", "GIT_CONFIG_VALUE_0": "0", "GIT_CONFIG_KEY_1": "core.fsync", "GIT_CONFIG_VALUE_1": "none",
           "GIT_AUTHOR_NAME": fakes.NAME, "GIT_AUTHOR_EMAIL": fakes.EMAIL, "GIT_COMMITTER_NAME": fakes.NAME, "GIT_COMMITTER_EMAIL": fakes.EMAIL}


def pytest_addoption(parser):
    parser.addoption("--real-vcs", action="store_true", help="run sdd's tests against real git and files instead of the in-memory fakes")
    parser.addoption("--dst-seed", type=int, help="replay one seed of the orchestrator's simulation (test_orchestrate_dst.py)")
    parser.addoption("--dst-seeds", type=int, help="how many seeds the orchestrator's simulation runs (else DST_SEEDS, else its default)")


def pytest_configure(config):
    config.addinivalue_line("markers", "fake_only: needs the in-memory fakes (fault injection); skipped under --real-vcs")


def real_vcs(config):
    # getoption's default: the option is unknown when this conftest isn't one pytest loads before parsing the command line
    return config.getoption("--real-vcs", default=False) or os.environ.get("SDD_TEST_VCS") == "git"


def pytest_runtest_setup(item):
    if item.get_closest_marker("fake_only") and real_vcs(item.config):
        pytest.skip("needs the in-memory fakes")


class Backend:
    """One kind of backend ("git" or "fake") for a test: the ports' adapters, and the setup the ports have no command for
    (making repos, merge commits, a file's bytes), done the same way for both. Paths are the test's `tmp_path`; the fake
    one only borrows the names.

    Called, it makes the usual setup: a repo with a commit on `main` pushed to a bare `origin`, and returns
    `(vcs, host, store_factory)`: the repo's `Vcs`, a `FakeHost` on the remote, and what makes a run's `Store` from its
    directory, as `FileStore(path)` does."""

    def __init__(self, kind, root):
        self.kind, self.root = kind, str(root)
        self.world = fakes.World() if kind == "fake" else None
        self.registry = fakes.RunsRegistry() if kind == "fake" else None

    def __call__(self, files=None):
        remote = self.init(os.path.join(self.root, "remote.git"), bare=True)
        vcs = self.clone(remote, os.path.join(self.root, "repo"))
        for name, text in (files or {"README.md": "A repo.\n"}).items():
            vcs.write_file(name, text)
        vcs.commit_all("first", ".")
        vcs.push("origin", "HEAD:refs/heads/main")
        self.set_remote_head(vcs)
        return vcs, self.host(remote), self.store

    def _git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True).stdout

    def vcs(self, path):
        return self.world.vcs(path) if self.world else GitVcs(path)

    def init(self, path, bare=False, branch="main"):
        if self.world:
            return self.world.init(path, bare=bare, branch=branch)
        os.makedirs(path, exist_ok=True)
        self._git("init", "-q", *(["--bare"] if bare else []), "-b", branch, cwd=path)
        return GitVcs(path)

    def clone(self, remote, path):
        """A clone of `remote` (a `Vcs`): origin, origin/HEAD, and the default branch checked out once there is one."""
        if self.world:
            return self.world.clone(remote.path, path)
        self._git("clone", "-q", remote.path, path, cwd=self.root)
        return GitVcs(path)

    def set_remote_head(self, vcs, remote="origin"):
        """<remote>/HEAD set to the remote's default branch, as a clone of a remote with commits has it."""
        if self.world:
            return self.world.set_remote_head(vcs.path, remote)
        self._git("remote", "set-head", remote, "-a", cwd=vcs.path)

    def add_remote(self, vcs, remote, name="origin"):
        """`git remote add`, which unlike a clone leaves origin/HEAD unset."""
        vcs.set_local_config(f"remote.{name}.url", remote.path)
        vcs.set_local_config(f"remote.{name}.fetch", f"+refs/heads/*:refs/remotes/{name}/*")

    def merge(self, vcs, rev, message, edit=None):
        """A merge commit of `rev` into HEAD (`git merge --no-ff`); `edit(vcs)` changes the files first, as a conflict
        resolved by hand. Its commit."""
        if self.world:
            return self.world.merge(vcs.path, rev, message, edit)
        how = ["--no-commit"] if edit else ["-m", message]  # a clean merge as agents run it: git's reflog tells the two apart
        r = subprocess.run(["git", "merge", "-q", "--no-ff", *how, rev], cwd=vcs.path, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if r.returncode and not edit:
            raise fakes.VcsError(f"merge {rev} failed:\n{r.stdout}{r.stderr}")
        if edit:
            edit(vcs)
            self._git("add", "-A", cwd=vcs.path)
            self._git("commit", "-q", "-m", message, cwd=vcs.path)
        return vcs.rev_parse("HEAD")

    def write_bytes(self, vcs, path, data, executable=False):
        full = os.path.join(vcs.path, path)
        if self.world:
            return self.world.write_bytes(full, data, fakes.EXEC if executable else fakes.FILE)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
        os.chmod(full, 0o755 if executable else 0o644)

    def symlink(self, vcs, target, path):
        full = os.path.join(vcs.path, path)
        if self.world:
            return self.world.symlink(target, full)
        os.symlink(target, full)

    def rmtree(self, path):
        if self.world:
            return self.world.rmtree(path)
        shutil.rmtree(path)

    def host(self, remote, **options):
        return fakes.FakeHost(remote, **options)

    def store(self, path):
        return fakes.MemoryStore(self.registry, path) if self.registry else FileStore(path)

    def runs(self, base):
        return fakes.MemoryRuns(self.registry, base) if self.registry else FileRuns(base)

    def read_log(self, path):
        """An agent's log (`Store.agent_log_path`), None when it has none."""
        if self.registry:
            return self.registry.logs.get(path)
        try:
            with open(path) as f:
                return f.read()
        except FileNotFoundError:
            return None

    def append_log(self, path, text):
        """What the agent writes to its log."""
        if self.registry:
            self.registry.logs[path] = self.registry.logs.get(path, "") + text
            return
        with open(path, "a") as f:
            f.write(text)

    def path(self, *parts):
        """A `VPath` under the backend's root, or at the absolute path `parts` name."""
        return VPath(self.vcs(self.root), os.path.join(self.root, *map(str, parts)))


class VPath:
    """What the tests do with a `pathlib.Path`, done through a `Vcs`, so on the fakes' files as on the disk. Not an
    `os.PathLike`: code that would open it as a real file fails instead of missing the fake one. `vcs` is git seen from
    the path, for the repo or worktree there."""

    def __init__(self, vcs, path):
        self.path = os.path.normpath(str(path))
        self.vcs = vcs.for_path(self.path)

    def __str__(self):
        return self.path

    def __repr__(self):
        return f"VPath({self.path!r})"

    def __eq__(self, other):
        return isinstance(other, VPath) and other.path == self.path

    def __hash__(self):
        return hash(self.path)

    def __lt__(self, other):
        return self.path < other.path

    def __truediv__(self, other):
        return VPath(self.vcs, os.path.join(self.path, str(other)))

    @property
    def name(self):
        return os.path.basename(self.path)

    @property
    def stem(self):
        return os.path.splitext(self.name)[0]

    @property
    def suffix(self):
        return os.path.splitext(self.name)[1]

    @property
    def parent(self):
        return VPath(self.vcs, os.path.dirname(self.path))

    @property
    def parts(self):
        return tuple(self.path.split(os.sep))

    def with_suffix(self, suffix):
        return VPath(self.vcs, os.path.splitext(self.path)[0] + suffix)

    def with_name(self, name):
        return self.parent / name

    def relative_to(self, other):
        return os.path.relpath(self.path, str(other))

    def exists(self):
        return self.vcs.exists(self.path)

    def is_file(self):
        return self.vcs.is_file(self.path)

    def is_dir(self):
        return self.vcs.is_dir(self.path)

    def read_text(self):
        return self.vcs.read_file(self.path)

    def write_text(self, text):
        self.vcs.write_file(self.path, text)

    def append_text(self, text):
        self.write_text((self.read_text() if self.exists() else "") + text)

    def edit(self, old, new, count=-1):
        """Replaces `old` with `new` in the file, failing when it isn't there: a hand edit."""
        text = self.read_text()
        assert old in text, f"{old!r} not in {self.path}"
        self.write_text(text.replace(old, new, count))

    def mkdir(self, parents=False, exist_ok=False):
        self.vcs.make_dir(self.path)

    def unlink(self):
        self.vcs.remove_file(self.path)

    def rename(self, target):
        target = target if isinstance(target, VPath) else VPath(self.vcs, target)
        self.vcs.move_file(self.path, target.path)
        return target

    def files(self):
        """Every file under the directory, as paths relative to it, in `os.walk`'s order."""
        return [os.path.relpath(p, self.path) for p in self.vcs.list_files(self.path)]

    def iterdir(self):
        """The directory's entries that are files or hold some (an empty directory has nothing for the `Vcs` to list)."""
        return iter([self / n for n in sorted({f.split(os.sep, 1)[0] for f in self.files()})])

    def glob(self, pattern):
        """The files under the directory matching `pattern`, a `*` matching within one path segment."""
        want = pattern.split("/")
        found = [f for f in self.files() if len(f.split(os.sep)) == len(want) and all(map(fnmatch.fnmatchcase, f.split(os.sep), want))]
        return iter([self / f for f in sorted(found)])

    def rglob(self, pattern):
        return iter([self / f for f in sorted(self.files()) if fnmatch.fnmatchcase(os.path.basename(f), pattern)])


@pytest.fixture
def make_backend(tmp_path, monkeypatch):
    """`make_backend(kind)`: a `Backend` of that kind ("git" or "fake"), in a directory of its own under `tmp_path`."""

    def make(kind):
        if kind == "git":
            for key, value in GIT_ENV.items():
                monkeypatch.setenv(key, value)
        monkeypatch.setenv("SDD_RETRY_SECONDS", "0,0")
        root = tmp_path / kind
        root.mkdir(exist_ok=True)
        return Backend(kind, root)

    return make


@pytest.fixture
def backend(request, make_backend):
    """The backend the run selects: "git" under `--real-vcs` or `SDD_TEST_VCS=git`, "fake" otherwise."""
    return make_backend("git" if real_vcs(request.config) else "fake")
