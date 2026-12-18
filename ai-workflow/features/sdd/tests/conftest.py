"""The backend sdd's tests run against (adr: 2026-12-17-ports-and-dst-for-sdd-testing): in memory (`FakeVcs`, `FakeHost`,
`MemoryStore`) by default, real `git` and files (`GitVcs`, `FileStore`) with `--real-vcs` or `SDD_TEST_VCS=git`, where the
tests marked `fake_only` (those that need the fakes' fault injection) are skipped.

`backend` is the selected one; `make_backend(kind)` makes either, for the tests that hold both to the same behavior.
"""
import os
import shutil
import subprocess

import pytest

import fakes
from sdd.ports import FileStore, GitVcs

# Fast, and blind to the machine's configuration. In the environment: `-c` arguments would move the subcommand that the
# tests' `git` wrappers find in $1. The identity is in the environment too, so the config holds only these two.
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "2",
           "GIT_CONFIG_KEY_0": "gc.auto", "GIT_CONFIG_VALUE_0": "0", "GIT_CONFIG_KEY_1": "core.fsync", "GIT_CONFIG_VALUE_1": "none",
           "GIT_AUTHOR_NAME": fakes.NAME, "GIT_AUTHOR_EMAIL": fakes.EMAIL, "GIT_COMMITTER_NAME": fakes.NAME, "GIT_COMMITTER_EMAIL": fakes.EMAIL}


def pytest_addoption(parser):
    parser.addoption("--real-vcs", action="store_true", help="run sdd's tests against real git and files instead of the in-memory fakes")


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
        r = subprocess.run(["git", "merge", "-q", "--no-ff", "--no-commit", rev], cwd=vcs.path, stdin=subprocess.DEVNULL, capture_output=True, text=True)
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
