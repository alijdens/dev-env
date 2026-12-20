"""In-memory stand-ins for the ports of `sdd.ports` (adr: 2026-12-17-ports-and-dst-for-sdd-testing): `FakeVcs` for git and
the files under it, `FakeHost` for the hosting service and `MemoryStore` for an orchestrated run's state, so tests run
without processes and inject outages deterministically.

`test_vcs_contract.py` holds `FakeVcs` to what `GitVcs` does. `FakeHost` reaches the repo only through the `Vcs` protocol,
so it serves either. Trees hash as git hashes them (the empty tree is git's), commits don't: they carry a fake clock.

Not modelled, on purpose: hooks (`verify` is accepted and ignored), tags, submodules, content filters and line-ending
conversion, symlinked directories, multi-valued config, merge methods other than squash, and history simplification
beyond "the commits that change the path".
"""
import contextlib
import difflib
import errno
import fnmatch
import hashlib
import json
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from sdd.errors import Error, Unreachable, retry_seconds  # noqa: E402
from sdd.ports import VcsError  # noqa: E402

FILE, EXEC, LINK, DIR = "100644", "100755", "120000", "40000"
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
NAME, EMAIL = "Fake", "fake@example.com"
NETWORK_DOWN = "fatal: unable to access the remote: Could not resolve host: example.com"
LOCK_LOST = "error: cannot lock ref 'refs/remotes/origin/main': is at 0a1be5e but expected 7ed339c"


def _hash(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


def _lines(data):
    return re.findall(rb"[^\n]*\n|[^\n]+$", data)


def _binary(data):
    return b"\0" in data[:8000]


def _text(data):
    """As a file opened in text mode, or `git show` run with `text=True`, reads it."""
    return data.decode().replace("\r\n", "\n").replace("\r", "\n")


def _not_found(path):
    return FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)


def _key(key):
    """Config keys as git compares them: section and name in any case, a subsection exactly."""
    parts = key.split(".")
    if len(parts) < 2:
        raise VcsError(f"error: key does not contain a section: {key}")
    return ".".join([parts[0].lower(), *parts[1:-1], parts[-1].lower()])


def _short(ref):
    for prefix in ("refs/heads/", "refs/tags/", "refs/remotes/", "refs/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


def _quote(path, space=False):
    """A path as git prints it with core.quotePath on; `space`: quoted for a space too, as `status` does."""
    raw = path.encode()
    if not any(c < 0x20 or c >= 0x7f or c in b'"\\' or (space and c == 0x20) for c in raw):
        return path
    named = {7: "\\a", 8: "\\b", 9: "\\t", 10: "\\n", 11: "\\v", 12: "\\f", 13: "\\r", 0x22: '\\"', 0x5c: "\\\\"}
    return '"' + "".join(named.get(c) or (f"\\{c:03o}" if c < 0x20 or c >= 0x7f else chr(c)) for c in raw) + '"'


def _bad_ref_name(ref):
    parts = ref.split("/")
    return (not ref or ".." in ref or "@{" in ref or "//" in ref or ref.endswith(("/", ".", ".lock"))
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", ref) or any(p.startswith(".") for p in parts))


def _df_conflict(refs, name):
    """Git's error for `name` next to a ref that has it as a directory, or is one of its directories."""
    for ref in refs:
        if ref.startswith(name + "/") or name.startswith(ref + "/"):
            return f"cannot lock ref '{name}': '{ref}' exists; cannot create '{name}'"
    return None


# --- line diffs and merges ------------------------------------------------------------------


def _matching_blocks(a, b):
    """(i, j, n) blocks of a minimal line diff of `a` into `b`: the LCS git's diff finds on inputs of a test's size."""
    pre = 0
    while pre < len(a) and pre < len(b) and a[pre] == b[pre]:
        pre += 1
    suf = 0
    while suf < len(a) - pre and suf < len(b) - pre and a[-1 - suf] == b[-1 - suf]:
        suf += 1
    ma, mb = a[pre:len(a) - suf], b[pre:len(b) - suf]
    inner = []
    if len(ma) * len(mb) > 4_000_000:
        inner = [blk for blk in difflib.SequenceMatcher(None, ma, mb, autojunk=False).get_matching_blocks() if blk[2]]
    elif ma and mb:
        n, m = len(ma), len(mb)
        table = [[0] * (m + 1) for _ in range(n + 1)]
        for i in range(n - 1, -1, -1):
            row, below = table[i], table[i + 1]
            for j in range(m - 1, -1, -1):
                row[j] = below[j + 1] + 1 if ma[i] == mb[j] else max(below[j], row[j + 1])
        i = j = 0
        while i < n and j < m:
            if ma[i] == mb[j]:
                if inner and inner[-1][0] + inner[-1][2] == i and inner[-1][1] + inner[-1][2] == j:
                    inner[-1] = (inner[-1][0], inner[-1][1], inner[-1][2] + 1)
                else:
                    inner.append((i, j, 1))
                i, j = i + 1, j + 1
            elif table[i + 1][j] >= table[i][j + 1]:
                i += 1
            else:
                j += 1
    blocks = [(0, 0, pre)] if pre else []
    blocks += [(i + pre, j + pre, n) for i, j, n in inner]
    return blocks + ([(len(a) - suf, len(b) - suf, suf)] if suf else [])


def _merge3(base, ours, theirs):
    """Git's line merge of two edits of `base`: (merged bytes, whether it conflicts). As in git, changes on adjacent lines
    conflict: only a line both sides left alone separates two changes."""
    b, o, t = _lines(base), _lines(ours), _lines(theirs)
    syncs, ma, mt = [], _matching_blocks(b, o), _matching_blocks(b, t)
    i = j = 0
    while i < len(ma) and j < len(mt):
        (bo, oo, no), (bt, tt, nt) = ma[i], mt[j]
        lo, hi = max(bo, bt), min(bo + no, bt + nt)
        if hi > lo:
            syncs.append((lo, hi, oo + lo - bo, tt + lo - bt))
        if bo + no < bt + nt:
            i += 1
        else:
            j += 1
    out, conflicted, zb, zo, zt = [], False, 0, 0, 0
    for lo, hi, so, st in syncs + [(len(b), len(b), len(o), len(t))]:
        cb, co, ct = b[zb:lo], o[zo:so], t[zt:st]
        if co == ct or ct == cb:
            out += co
        elif co == cb:
            out += ct
        else:
            conflicted = True
            out += [b"<<<<<<< ours\n", *co, b"=======\n", *ct, b">>>>>>> theirs\n"]
        out += b[lo:hi]
        zb, zo, zt = hi, so + hi - lo, st + hi - lo
    return b"".join(out), conflicted


def _similarity(a, b):
    la, lb = _lines(a), _lines(b)
    same = sum(len(line) for i, _, n in _matching_blocks(la, lb) for line in la[i:i + n])
    return same / max(len(a), len(b))


def _renames(gone, new, blob):
    """{old: new} for the files of `gone` ({path: (mode, blob)}) that moved to one of `new`: the same content first, then
    the most alike above git's 50%. Empty and binary files never count as moved by likeness."""
    pairs, taken, by_sha = {}, set(), {}
    for path, (_, sha) in sorted(new.items()):
        if sha != EMPTY_BLOB:
            by_sha.setdefault(sha, []).append(path)
    for path, (_, sha) in sorted(gone.items()):
        if by_sha.get(sha):
            pairs[path] = by_sha[sha].pop(0)
            taken.add(pairs[path])
    scored = []
    for old, (_, s1) in gone.items():
        a = blob(s1)
        if old in pairs or not a or _binary(a):
            continue
        for path, (_, s2) in new.items():
            b = blob(s2)
            if path not in taken and b and not _binary(b) and (score := _similarity(a, b)) >= 0.5:
                scored.append((-score, old, path))
    for _, old, path in sorted(scored):
        if old not in pairs and path not in taken:
            pairs[old] = path
            taken.add(path)
    return pairs


# --- patterns: pathspecs, ignore and attribute files ---------------------------------------


class _Spec:
    """Git pathspecs given from `prefix` (the command's directory, from the top of the repo): prefixes, globs and
    `:(exclude)`/`:!` exclusions. With none, `default`."""

    def __init__(self, specs, prefix="", default=""):
        self.incl, self.excl = [], []
        for s in specs:
            magic = re.match(r":\(exclude\)|:[!^]", s)
            into = self.excl if magic else self.incl
            s = s[magic.end():] if magic else s
            p = s[2:] if s.startswith(":/") else os.path.normpath(os.path.join(prefix, s))
            into.append("" if p == "." else p)
        if not self.incl:
            self.incl = [default]

    @staticmethod
    def _hit(path, s):
        return not s or path == s or path.startswith(s + "/") or (any(c in s for c in "*?[") and fnmatch.fnmatchcase(path, s))

    def match(self, path):
        return any(self._hit(path, s) for s in self.incl) and not any(self._hit(path, s) for s in self.excl)

    def holds_dir(self, d):
        """Whether the directory `d` is at or under an included path: what `status` may show as one untracked entry."""
        return any(not s or d == s or d.startswith(s + "/") for s in self.incl)


def _wildmatch(pattern):
    """A gitignore/gitattributes glob as a regex: `*` and `?` stay within a directory, `**` crosses them."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out, i = out + "/.*", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        elif pattern[i] == "[" and (end := pattern.find("]", i + 2)) != -1:
            cls = pattern[i + 1:end]
            out, i = out + "[" + ("^" + cls[1:] if cls.startswith("!") else cls).replace("\\", "\\\\") + "]", end + 1
        elif pattern[i] == "\\" and i + 1 < len(pattern):
            out, i = out + re.escape(pattern[i + 1]), i + 2
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out, re.S)


class _Rules:
    """The lines of ignore or attribute files, in increasing precedence: the last one matching a path decides."""

    def __init__(self):
        self.rules = []  # (directory of the file, regex, payload, directories only, matched against the name alone)

    def add(self, text, base, attributes=False):
        for line in text.splitlines():
            line = line.rstrip("\r")
            if not line.strip() or line.startswith("#"):
                continue
            if attributes:
                pattern, *payload = line.split()
            else:
                pattern = re.sub(r"(?<!\\) +$", "", line)
                payload = not pattern.startswith("!")
                pattern = pattern[1:] if pattern.startswith(("!", "\\")) else pattern
            dir_only = pattern.endswith("/")
            pattern = pattern.rstrip("/")
            self.rules.append((base, _wildmatch(pattern.lstrip("/")), payload, dir_only, "/" not in pattern))

    def hits(self, path, is_dir=False):
        """The payloads of the rules matching `path`, in precedence order."""
        for base, rx, payload, dir_only, by_name in self.rules:
            if base and not path.startswith(base + "/"):
                continue
            sub = path[len(base) + 1:] if base else path
            if (is_dir or not dir_only) and rx.fullmatch(sub.rsplit("/", 1)[-1] if by_name else sub):
                yield payload

    def ignored(self, path):
        parts = path.split("/")
        for k in range(1, len(parts)):
            if [*self.hits("/".join(parts[:k]), True)][-1:] == [True]:
                return True  # git doesn't look into an ignored directory, so nothing under it is taken back
        return [*self.hits(path)][-1:] == [True]


# ERE classes git takes and Python's re doesn't.
_CLASSES = {"space": r"\s", "digit": "0-9", "alpha": "A-Za-z", "alnum": "0-9A-Za-z", "upper": "A-Z", "lower": "a-z",
            "xdigit": "0-9A-Fa-f", "blank": r" \t", "punct": r"!-/:-@\[-`{-~"}


def _ere(pattern):
    return re.compile(re.sub(r"\[:(\w+):\]", lambda m: _CLASSES[m.group(1)], pattern))


# --- the world: repos, objects and files ----------------------------------------------------


@dataclass
class _File:
    data: bytes
    mode: str = FILE


@dataclass(frozen=True)
class _Commit:
    tree: str
    parents: tuple
    message: str
    time: int


@dataclass
class _Worktree:
    root: str
    id: "str | None"  # None for a repo's main worktree
    head: str  # "refs/heads/<branch>", or the commit of a detached HEAD
    index: dict = field(default_factory=dict)  # path -> (mode, blob)
    conflicts: set = field(default_factory=set)  # what a merge left unmerged
    fetch_head: list = field(default_factory=list)  # commits, the first one what FETCH_HEAD names
    made: list = field(default_factory=list)  # the commits made here, as `commits_made` has them


@dataclass
class _Repo:
    common: str
    bare: bool
    head: str = "refs/heads/main"  # a bare repo's HEAD
    refs: dict = field(default_factory=dict)
    symrefs: dict = field(default_factory=dict)
    config: dict = field(default_factory=dict)
    objs: set = field(default_factory=set)  # the objects this repo has: what it made or was sent
    worktrees: list = field(default_factory=list)  # the main one first; none in a bare repo
    fetch_head: list = field(default_factory=list)


class World:
    """One machine's repos and files, all in memory: the `FakeVcs`s made from it see the same ones, as `GitVcs`s see one
    disk. Paths are absolute strings, and nothing touches the real filesystem.

    `outage(verb, attempts)` makes the next `attempts` tries of `fetch`, `push` or `ls_remote` fail on the network (-1:
    until `restore`); a call that retries makes as many tries as `GitVcs` would, so a short outage passes and a long one
    raises `Unreachable`. `attempts` records every try."""

    def __init__(self, config=None):
        self.objects = {}  # sha -> ("blob", bytes) | ("tree", flat {path: (mode, sha)}, entry shas) | ("commit", _Commit)
        self.files = {}  # path -> _File
        self.dirs = {"/"}
        self.repos = {}  # common dir -> _Repo
        self.roots = {}  # worktree root -> (_Repo, _Worktree)
        self.config = {_key(k): v for k, v in (config or {}).items()}  # as GIT_CONFIG_*: over every repo's own
        self.time = 1_700_000_000
        self.outages = {}
        self.lost_locks = {}
        self.attempts = []
        self.store_blob(b"")  # the base of a file both sides of a merge add

    # What a test sets up with git's porcelain or the shell, which the protocol leaves out.

    def vcs(self, path):
        return FakeVcs(self, path)

    def init(self, path, bare=False, branch="main"):
        path = os.path.normpath(path)
        common = path if bare else os.path.join(path, ".git")
        repo = self.repos[common] = _Repo(common, bare, head=f"refs/heads/{branch}")
        self.mkdirs(common)
        if not bare:
            wt = _Worktree(path, None, f"refs/heads/{branch}")
            repo.worktrees.append(wt)
            self.roots[path] = (repo, wt)
        return FakeVcs(self, path)

    def clone(self, source, path):
        """`git clone source path`: origin with its HEAD, and its default branch checked out."""
        src = self.repo_at(source)
        branch = _short(src.head if src.bare else src.worktrees[0].head)
        vcs = self.init(path, branch=branch)
        vcs.set_local_config("remote.origin.url", os.path.normpath(source))
        vcs.set_local_config("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        vcs.fetch("origin", retry=False)
        if f"refs/remotes/origin/{branch}" in vcs._repo()[0].refs:
            self.set_remote_head(path)
            vcs.reset_hard(f"refs/remotes/origin/{branch}")
        return vcs

    def set_remote_head(self, path, remote="origin"):
        """`git remote set-head <remote> -a`: <remote>/HEAD names the remote's default branch."""
        vcs = FakeVcs(self, path)
        repo, _ = vcs._repo()
        repo.symrefs[f"refs/remotes/{remote}/HEAD"] = f"refs/remotes/{remote}/{vcs.remote_head(remote)}"

    def merge(self, path, rev, message, edit=None):
        """`git merge --no-ff`: a commit with HEAD and `rev` for parents, of git's merge of the two; `edit(vcs)` changes
        the worktree first (a conflict resolved by hand). Raises `VcsError` on a conflict left unresolved."""
        vcs = FakeVcs(self, path)
        repo, wt = vcs._repo()
        head, other = vcs._head_commit(repo, wt), vcs._commit(repo, wt, rev)
        conflicts = vcs._merge_into(repo, wt, other)
        if edit:
            edit(vcs)
            vcs._stage(repo, wt, _Spec([]))
        elif conflicts:
            raise VcsError(f"merge {rev} failed:\nAutomatic merge failed; fix conflicts and then commit the result.")
        sha = vcs._new_commit(repo, vcs._store_tree(repo, wt.index), (head, other), message)
        vcs._set_head(repo, wt, sha)
        wt.made.insert(0, sha)
        return sha

    def write_bytes(self, path, data, mode=FILE):
        self.put(os.path.normpath(path), data, mode)

    def symlink(self, target, path):
        self.put(os.path.normpath(path), target.encode(), LINK)

    def rmtree(self, path):
        path = os.path.normpath(path)
        under = path.rstrip("/") + "/"
        for p in [p for p in self.files if p == path or p.startswith(under)]:
            del self.files[p]
        self.dirs -= {d for d in self.dirs if d == path or d.startswith(under)}

    def outage(self, verb, attempts=-1):
        self.outages[verb] = attempts

    def restore(self, verb=None):
        if verb is None:
            self.outages.clear()
        else:
            self.outages.pop(verb, None)

    def lose_locks(self, attempts, verb="fetch"):
        """The next `attempts` tries of a fetch fail to lock a ref another process moved, which `GitVcs` tries again as
        it does an outage but ends in a plain `VcsError`."""
        self.lost_locks[verb] = self.lost_locks.get(verb, 0) + attempts

    def repo_at(self, path):
        path = os.path.normpath(path)
        repo = self.repos.get(path) or self.repos.get(os.path.join(path, ".git"))
        if repo is None:
            raise VcsError(f"fatal: '{path}' does not appear to be a git repository\nfatal: Could not read from remote repository.")
        return repo

    # The filesystem.

    def mkdirs(self, path):
        while path not in self.dirs:
            if path in self.files:
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), path)
            self.dirs.add(path)
            path = os.path.dirname(path)

    def put(self, path, data, mode=None):
        if path in self.dirs:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        self.mkdirs(os.path.dirname(path))
        old = self.files.get(path)
        self.files[path] = _File(data, mode or (old.mode if old else FILE))

    def follow(self, path):
        for _ in range(40):
            f = self.files.get(path)
            if f is None or f.mode != LINK:
                return path
            path = os.path.normpath(os.path.join(os.path.dirname(path), f.data.decode()))
        return path

    def has_children(self, d):
        under = d.rstrip("/") + "/"
        return any(p.startswith(under) for p in self.files) or any(x.startswith(under) for x in self.dirs)

    def prune_dirs(self, d, stop):
        """Removes `d` and its parents up to `stop` while they are empty, as git does for the directories it empties."""
        while d != stop and d.startswith(stop + "/") and d in self.dirs and not self.has_children(d):
            self.dirs.discard(d)
            d = os.path.dirname(d)

    # Objects.

    def blob(self, sha):
        return self.objects[sha][1]

    def store_blob(self, data):
        sha = _hash("blob", data)
        self.objects.setdefault(sha, ("blob", data))
        return sha

    def store_tree(self, flat):
        """The tree of `flat` ({path: (mode, blob)}), hashed as git hashes it, with its subtrees."""
        dirs, entries = {}, {}
        for path, (mode, sha) in flat.items():
            top, sep, rest = path.partition("/")
            if sep:
                dirs.setdefault(top, {})[rest] = (mode, sha)
            else:
                entries[top] = (mode, sha)
        for name, sub in dirs.items():
            entries[name] = (DIR, self.store_tree(sub))
        order = sorted(entries.items(), key=lambda e: e[0].encode() + (b"/" if e[1][0] == DIR else b""))
        sha = _hash("tree", b"".join(f"{mode} {name}".encode() + b"\0" + bytes.fromhex(s) for name, (mode, s) in order))
        self.objects.setdefault(sha, ("tree", dict(flat), tuple(s for _, (_, s) in order)))
        return sha

    def give(self, repo, sha):
        """`repo` gets the object and everything it reaches, as a fetch or a push sends them."""
        todo = [sha]
        while todo:
            s = todo.pop()
            if s in repo.objs or s not in self.objects:
                continue
            repo.objs.add(s)
            obj = self.objects[s]
            if obj[0] == "commit":
                todo += [obj[1].tree, *obj[1].parents]
            elif obj[0] == "tree":
                todo += obj[2]


# --- the Vcs -----------------------------------------------------------------------------


class FakeVcs:
    """`sdd.ports.Vcs` over a `World`."""

    def __init__(self, world, path):
        self.world = world
        self.path = os.path.abspath(path)

    def __repr__(self):
        return f"FakeVcs({self.path!r})"

    def for_path(self, path):
        return FakeVcs(self.world, self._at(path))

    def _at(self, path):
        return os.path.normpath(os.path.join(self.path, path))

    # Files.

    def exists(self, path):
        p = self.world.follow(self._at(path))
        return p in self.world.files or p in self.world.dirs

    def lexists(self, path):
        p = self._at(path)
        return p in self.world.files or p in self.world.dirs

    def is_file(self, path):
        return self.world.follow(self._at(path)) in self.world.files

    def is_dir(self, path):
        return self.world.follow(self._at(path)) in self.world.dirs

    def read_file(self, path, rev=None):
        if rev is not None:
            repo, wt = self._find()
            sha = self._resolve(repo, wt, f"{rev}:{path}") if repo else None
            if sha is None or sha not in repo.objs or self.world.objects[sha][0] != "blob":
                raise FileNotFoundError(f"{rev}:{path}")
            return _text(self.world.blob(sha))
        return _text(self.read_bytes(path))

    def read_bytes(self, path):
        p = self.world.follow(self._at(path))
        if p in self.world.dirs:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), p)
        if p not in self.world.files:
            raise _not_found(p)
        return self.world.files[p].data

    def file_size(self, path):
        return len(self.read_bytes(path))

    def list_files(self, *prefixes, rev=None, hidden=True):
        if rev is not None:
            repo, wt = self._repo()
            flat = self._flat(repo, wt, rev)
            prefix = self._prefix(wt)
            spec = _Spec(prefixes, prefix, default=prefix)
            return [os.path.relpath(p, prefix or ".") for p in sorted(flat) if spec.match(p)]
        found = []
        for prefix in prefixes:
            top = self._at(prefix)
            if self.is_file(prefix):
                found.append(prefix)
            if top in self.world.dirs:
                found += self._walk(top, os.path.normpath(prefix), hidden)
        return found

    def _walk(self, top, name, hidden):
        """os.walk's order, top down with sorted names: a directory's files, then each subdirectory."""
        under = top.rstrip("/") + "/"
        files = sorted(p[len(under):] for p in self.world.files if p.startswith(under) and "/" not in p[len(under):])
        subs = sorted(d[len(under):] for d in self.world.dirs if d.startswith(under) and "/" not in d[len(under):])
        out = [os.path.join(name, f) for f in files]
        for sub in subs:
            if hidden or not sub.startswith("."):
                out += self._walk(under + sub, os.path.normpath(os.path.join(name, sub)), hidden)
        return out

    def batch_read_blobs(self, rev, paths):
        repo, wt = self._repo()
        texts = {}
        for p in paths:
            sha = self._resolve(repo, wt, f"{rev}:{p}")
            if sha in repo.objs and self.world.objects[sha][0] == "blob":
                texts[p] = _text(self.world.blob(sha))
        return texts

    def write_file(self, path, text):
        self.world.put(self.world.follow(self._at(path)), text.encode())

    def copy_file(self, src, dst):
        p = self.world.follow(self._at(src))
        if p not in self.world.files:
            raise _not_found(p)
        f = self.world.files[p]
        self.world.put(self._at(dst), f.data, f.mode)

    def move_file(self, src, dst):
        s, d = self._at(src), self._at(dst)
        w = self.world
        if s not in w.files and s not in w.dirs:
            raise _not_found(s)
        w.mkdirs(os.path.dirname(d))
        if s in w.files:
            if d in w.dirs:
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), d)
            w.files[d] = w.files.pop(s)
            return
        under = s + "/"
        for p in [p for p in w.files if p.startswith(under)]:
            w.files[d + p[len(s):]] = w.files.pop(p)
        for x in sorted(x for x in w.dirs if x == s or x.startswith(under)):
            w.dirs.discard(x)
            w.dirs.add(d + x[len(s):])

    def remove_file(self, path):
        p = self._at(path)
        if p in self.world.dirs:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), p)
        if p not in self.world.files:
            raise _not_found(p)
        del self.world.files[p]

    def make_dir(self, path):
        self.world.mkdirs(self._at(path))

    # The repo.

    def _find(self):
        """(repo, worktree) of the path: the worktree is None in a bare repo; (None, None) outside any."""
        w, p = self.world, self.path
        while True:
            hit = w.roots.get(p)
            if hit and os.path.join(p, ".git") in (w.files if hit[1].id else w.dirs):
                return hit
            repo = w.repos.get(p)
            if repo is not None and repo.bare:
                return repo, None
            if p == "/":
                return None, None
            p = os.path.dirname(p)

    def _repo(self, worktree=False):
        repo, wt = self._find()
        if repo is None:
            raise VcsError(f"fatal: not a git repository (or any of the parent directories): {self.path}",
                           "fatal: not a git repository (or any of the parent directories): .git")
        if worktree and wt is None:
            raise VcsError("fatal: this operation must be run in a work tree")
        return repo, wt

    def _prefix(self, wt):
        if wt is None:
            return ""
        rel = os.path.relpath(self.path, wt.root)
        return "" if rel == "." else rel

    def toplevel(self):
        _, wt = self._find()
        if wt is None:
            raise Error(f"not inside a git repository: {self.path}")
        return wt.root

    def git_common_dir(self):
        self.toplevel()
        return self._find()[0].common

    # Git's paths that every worktree shares; the rest of the git dir is each worktree's own.
    _COMMON = ("branches", "common", "config", "description", "hooks", "info", "logs", "lost-found", "objects", "packed-refs",
               "refs", "remotes", "rr-cache", "shallow", "worktrees")
    _OWN = ("info/sparse-checkout", "logs/HEAD", "refs/bisect", "refs/worktree", "refs/rewritten")

    def git_path(self, name):
        repo, wt = self._repo()
        own = name.split("/")[0] not in self._COMMON or any(name == x or name.startswith(x + "/") for x in self._OWN)
        if wt is None or wt.id is None or not own:
            return os.path.join(repo.common, name)
        return os.path.join(repo.common, "worktrees", wt.id, name)

    def local_config(self, key):
        repo, _ = self._find()
        return repo.config.get(_key(key)) if repo else None

    def set_local_config(self, key, value):
        repo, _ = self._repo()
        repo.config[_key(key)] = value

    def config_get(self, key):
        repo, _ = self._find()
        k = _key(key)
        return self.world.config.get(k) or (repo.config.get(k) if repo else None)

    def remote_url(self, remote):
        repo, _ = self._find()
        return repo.config.get(_key(f"remote.{remote}.url")) if repo else None

    def remote_head(self, remote):
        repo, _ = self._find()
        try:
            target = self._reach(repo, remote, "ls_remote", retry=False) if repo else None
        except (VcsError, Unreachable):
            return None
        head = target.head if target and target.bare else target.worktrees[0].head if target else ""
        return _short(head) if head.startswith("refs/heads/") and head in target.refs else None

    # Revisions.

    def _head(self, repo, wt):
        return wt.head if wt else repo.head

    def _head_commit(self, repo, wt):
        head = self._head(repo, wt)
        return repo.refs.get(head) if head.startswith("refs/") else head

    def _set_head(self, repo, wt, sha):
        head = self._head(repo, wt)
        if head.startswith("refs/"):
            repo.refs[head] = sha
        else:
            wt.head = sha

    def _ref(self, repo, wt, name):
        if name == "HEAD":
            return self._head_commit(repo, wt)
        if name == "FETCH_HEAD":
            fetched = wt.fetch_head if wt else repo.fetch_head
            return fetched[0] if fetched else None
        if re.fullmatch(r"[0-9a-f]{40}", name):
            return name  # as `rev-parse --verify` does, whether or not the repo has it
        for full in (name, f"refs/{name}", f"refs/tags/{name}", f"refs/heads/{name}", f"refs/remotes/{name}", f"refs/remotes/{name}/HEAD"):
            if full in repo.symrefs:
                full = repo.symrefs[full]
            if full in repo.refs:
                return repo.refs[full]
        if re.fullmatch(r"[0-9a-f]{4,39}", name):
            hits = [o for o in repo.objs if o.startswith(name)]
            return hits[0] if len(hits) == 1 else None
        return None

    def _resolve(self, repo, wt, rev):
        """The object `rev` names, git's revision syntax as sdd uses it; None when it names none."""
        if ":" in rev and not rev.startswith(":"):
            base, _, path = rev.partition(":")
            sha = self._resolve(repo, wt, base or "HEAD")
            flat = self._flat_of(sha) if sha in repo.objs else None
            if flat is None:
                return None
            path = os.path.normpath(os.path.join(self._prefix(wt), path)) if path.startswith(("./", "../")) else path.strip("/")
            if path in ("", "."):
                return self.world.store_tree(flat)
            if path in flat:
                return flat[path][1]
            sub = {p[len(path) + 1:]: e for p, e in flat.items() if p.startswith(path + "/")}
            return self.world.store_tree(sub) if sub else None
        m = re.search(r"(\^\{(commit|tree|)\}|~\d*|\^\d*)$", rev)
        if not m or m.start() == 0:
            return self._ref(repo, wt, rev)
        sha = self._resolve(repo, wt, rev[:m.start()])
        obj = self.world.objects.get(sha) if sha in repo.objs else None
        suffix = m.group(1)
        if obj is None:
            return None
        if suffix in ("^{commit}", "^{}"):
            return sha if obj[0] == "commit" else None
        if suffix == "^{tree}":
            return obj[1].tree if obj[0] == "commit" else sha if obj[0] == "tree" else None
        if obj[0] != "commit":
            return None
        if suffix.startswith("~"):
            for _ in range(int(suffix[1:] or 1)):
                parents = self.world.objects[sha][1].parents
                if not parents:
                    return None
                sha = parents[0]
            return sha
        n = int(suffix[1:] or 1)
        return sha if n == 0 else (obj[1].parents[n - 1] if len(obj[1].parents) >= n else None)

    def _flat_of(self, sha):
        obj = self.world.objects.get(sha) if sha else None
        if obj is None:
            return None
        if obj[0] == "commit":
            return self.world.objects[obj[1].tree][1]
        return obj[1] if obj[0] == "tree" else None

    def _flat(self, repo, wt, rev):
        sha = self._resolve(repo, wt, rev)
        flat = self._flat_of(sha) if sha in repo.objs else None
        if flat is None:
            raise VcsError(f"fatal: bad revision '{rev}'", f"fatal: bad revision '{rev}'")
        return flat

    def _commit(self, repo, wt, rev, check=True):
        sha = self._resolve(repo, wt, rev)
        if sha in repo.objs and self.world.objects[sha][0] == "commit":
            return sha
        if check:
            raise VcsError(f"fatal: bad revision '{rev}'", f"fatal: bad revision '{rev}'")
        return None

    def _parents(self, sha):
        return self.world.objects[sha][1].parents

    def _ancestors(self, sha):
        seen, todo = set(), [sha]
        while todo:
            c = todo.pop()
            if c not in seen:
                seen.add(c)
                todo += self._parents(c)
        return seen

    def _walk_commits(self, tips, excluded=(), first_parent=False):
        """The commits of `tips` without those of `excluded`, newest first."""
        hidden = set()
        for e in excluded:
            hidden |= self._ancestors(e)
        seen, todo = set(), list(tips)
        while todo:
            c = todo.pop()
            if c in seen or c in hidden:
                continue
            seen.add(c)
            parents = self._parents(c)
            todo += parents[:1] if first_parent else parents
        return sorted(seen, key=lambda c: (-self.world.objects[c][1].time, c))

    def _range(self, repo, wt, revs):
        if ".." in revs:
            old, new = revs.split("..", 1)
            return [self._commit(repo, wt, new or "HEAD")], [self._commit(repo, wt, old or "HEAD")]
        return [self._commit(repo, wt, revs)], []

    def _touches(self, sha, spec):
        flat, parents = self._flat_of(sha), self._parents(sha)
        if not parents:
            return any(spec.match(p) for p in flat)
        return all(any(spec.match(p) for p in self._changes(self._flat_of(par), flat)) for par in parents)

    @staticmethod
    def _changes(a, b):
        return [p for p in sorted(set(a) | set(b)) if a.get(p) != b.get(p)]

    def symbolic_ref(self, ref):
        repo, wt = self._find()
        if repo is None:
            return None
        target = self._head(repo, wt) if ref == "HEAD" else repo.symrefs.get(ref, "")
        return _short(target) if target.startswith("refs/") else None

    def rev_parse(self, rev, check=True):
        repo, wt = self._find()
        sha = self._resolve(repo, wt, rev) if repo else None
        if sha is None and check:
            raise VcsError(f"git rev-parse --verify -q {rev} failed:\n", "", ["git", "rev-parse", "--verify", "-q", rev])
        return sha

    def cat_file_exists(self, rev):
        repo, wt = self._find()
        return bool(repo) and self._resolve(repo, wt, rev) in repo.objs

    def merge_base_is_ancestor(self, ancestor, rev):
        repo, wt = self._find()
        if repo is None:
            return False
        a, b = self._commit(repo, wt, ancestor, check=False), self._commit(repo, wt, rev, check=False)
        return bool(a and b) and a in self._ancestors(b)

    def rev_list(self, revs, first_parent=False):
        repo, wt = self._repo()
        return self._walk_commits(*self._range(repo, wt, revs), first_parent=first_parent)

    def rev_list_count(self, revs, path):
        repo, wt = self._repo()
        spec = _Spec([path], self._prefix(wt))
        return sum(self._touches(c, spec) for c in self._walk_commits(*self._range(repo, wt, revs)))

    def parents(self, commit):
        repo, wt = self._repo()
        return list(self._parents(self._commit(repo, wt, commit)))

    def log(self, rev, fmt="%H", exclude=(), not_on_remote=None, limit=None, path=None):
        repo, wt = self._repo()
        hidden = [self._commit(repo, wt, e) for e in exclude]
        if not_on_remote:
            hidden += [sha for ref, sha in repo.refs.items() if ref.startswith(f"refs/remotes/{not_on_remote}/")]
        commits = self._walk_commits([self._commit(repo, wt, rev)], hidden)
        if path:
            spec = _Spec([path], self._prefix(wt))
            commits = [c for c in commits if self._touches(c, spec)]
        return "".join(self._format(fmt, c) + "\n" for c in commits[:limit or None]).splitlines()

    def _format(self, fmt, sha):
        c = self.world.objects[sha][1]
        paragraphs = c.message.split("\n\n", 1)
        fields = {"H": sha, "h": sha[:7], "T": c.tree, "t": c.tree[:7], "P": " ".join(c.parents), "p": " ".join(p[:7] for p in c.parents),
                  "s": " ".join(paragraphs[0].split("\n")).strip(), "b": paragraphs[1] if len(paragraphs) > 1 else "", "B": c.message,
                  "an": NAME, "ae": EMAIL, "cn": NAME, "ce": EMAIL, "at": str(c.time), "ct": str(c.time), "n": "\n", "%": "%"}
        return re.sub(r"%(an|ae|cn|ce|at|ct|[HhTtPpsbBn%])", lambda m: fields[m.group(1)], fmt)

    # Merges.

    def _merge_bases(self, a, b):
        common = self._ancestors(a) & self._ancestors(b)
        return sorted(c for c in common if not any(c != d and c in self._ancestors(d) for d in common))

    def _base_flat(self, bases):
        """The tree to merge from: the merge base, or with several (criss-cross), git's merge of them."""
        if len(bases) == 1:
            return self._flat_of(bases[0])
        inner = self._merge_bases(bases[0], bases[1])
        base = self._base_flat(inner) if inner else {}
        return self._merge_flats(base, self._flat_of(bases[0]), self._flat_of(bases[1]))[0]

    def _merge_entry(self, b, o, t):
        """One file changed on both sides: ((mode, blob), conflicted)."""
        if o == t or t == b:
            return o, False
        if o == b:
            return t, False
        mode = o[0] if o[0] == t[0] or t[0] == b[0] else t[0] if o[0] == b[0] else None
        if o[1] == t[1] or t[1] == b[1]:
            return (mode or o[0], o[1]), mode is None
        if o[1] == b[1]:
            return (mode or o[0], t[1]), mode is None
        bo, oo, to = (self.world.blob(e[1]) for e in (b, o, t))
        if LINK in (b[0], o[0], t[0]) or any(_binary(x) for x in (bo, oo, to)):
            return (mode or o[0], o[1]), True
        data, conflicted = _merge3(bo, oo, to)
        return (mode or o[0], self.world.store_blob(data)), conflicted or mode is None

    def _merge_flats(self, base, ours, theirs):
        """Git's merge of two trees from `base`, renames followed: (merged {path: entry}, conflicted paths)."""
        blob = self.world.blob
        moved_o = _renames({p: e for p, e in base.items() if p not in ours}, {p: e for p, e in ours.items() if p not in base}, blob)
        moved_t = _renames({p: e for p, e in base.items() if p not in theirs}, {p: e for p, e in theirs.items() if p not in base}, blob)
        out, conflicts = {}, set()

        def put(path, entry, conflicted=False):
            if conflicted or (path in out and out[path] != entry):
                conflicts.add(path)
            out[path] = entry

        for p, b in base.items():
            po, pt = moved_o.get(p, p if p in ours else None), moved_t.get(p, p if p in theirs else None)
            o, t = ours.get(po), theirs.get(pt)
            if o is None and t is None:
                continue
            if o is None or t is None:  # deleted on one side
                kept, path = (t, pt) if o is None else (o, po)
                if kept != b or path != p:
                    put(path, kept, conflicted=True)
                continue
            if po != pt and p not in (po, pt):  # moved apart
                put(po, o, True)
                put(pt, t, True)
                continue
            put(pt if po == p else po, *self._merge_entry(b, o, t))
        added_o = {p: e for p, e in ours.items() if p not in base and p not in moved_o.values()}
        added_t = {p: e for p, e in theirs.items() if p not in base and p not in moved_t.values()}
        for p in sorted(set(added_o) | set(added_t)):
            o, t = added_o.get(p), added_t.get(p)
            if o and t and o != t:
                put(p, *self._merge_entry((o[0], EMPTY_BLOB), o, t))
                conflicts.add(p)
            else:
                put(p, o or t)
        for p in list(out):
            parts = p.split("/")
            for k in range(1, len(parts)):
                if "/".join(parts[:k]) in out:
                    conflicts |= {p, "/".join(parts[:k])}
        return out, conflicts

    def merge_tree(self, ours, theirs):
        repo, wt = self._find()
        if repo is None:
            return None, []
        o, t = self._commit(repo, wt, ours, check=False), self._commit(repo, wt, theirs, check=False)
        bases = self._merge_bases(o, t) if o and t else []
        if not bases:
            return None, []
        flat, conflicts = self._merge_flats(self._base_flat(bases), self._flat_of(o), self._flat_of(t))
        return self._store_tree(repo, flat), sorted(conflicts)

    def _merge_into(self, repo, wt, other):
        """Git's merge of `other` into HEAD, onto the index and the files without committing: the conflicted paths."""
        head = self._head_commit(repo, wt)
        head_flat = self._flat_of(head) if head else {}
        if wt.conflicts or wt.index != head_flat:
            raise VcsError("error: Your local changes to the following files would be overwritten by merge:\n"
                           + "\n".join(self._changes(head_flat, wt.index) or sorted(wt.conflicts)))
        if head and other in self._ancestors(head):
            return set()
        bases = self._merge_bases(head, other) if head else []
        if head and not bases:
            raise VcsError("fatal: refusing to merge unrelated histories")
        flat, conflicts = self._merge_flats(self._base_flat(bases) if bases else {}, head_flat, self._flat_of(other))
        changed = self._changes(head_flat, flat)
        files, _ = self._wt_files(wt)
        dirty = [p for p in changed if p in head_flat and self._entry(files.get(p)) != head_flat[p]]
        if dirty:
            raise VcsError("error: Your local changes to the following files would be overwritten by merge:\n" + "\n".join(dirty))
        for p in changed:
            if p in flat:
                self._write(wt, p, flat[p])
                if p not in conflicts:
                    wt.index[p] = flat[p]
            else:
                self._unlink(wt, p)
                wt.index.pop(p, None)
        wt.conflicts |= conflicts
        return conflicts

    def merge_squash(self, rev):
        repo, wt = self._repo(worktree=True)
        conflicts = self._merge_into(repo, wt, self._commit(repo, wt, rev))
        if conflicts:
            raise VcsError("Automatic merge failed; fix conflicts and then commit the result.\n"
                           + "".join(f"CONFLICT (content): Merge conflict in {p}\n" for p in sorted(conflicts)))

    # Diffs.

    def hash_object(self, path):
        p = self.world.follow(self._at(path))
        if p not in self.world.files:
            raise VcsError(f"fatal: could not open '{path}' for reading: No such file or directory")
        return _hash("blob", self.world.files[p].data)

    def diff_numstat(self, old, new):
        repo, wt = self._repo()
        a, b = self._flat(repo, wt, old), self._flat(repo, wt, new)
        out = []
        for p in self._changes(a, b):
            da, db = (self.world.blob(e[1]) if e else b"" for e in (a.get(p), b.get(p)))
            if _binary(da) or _binary(db):
                out.append(("-", "-", p))
                continue
            la, lb = _lines(da), _lines(db)
            same = sum(n for _, _, n in _matching_blocks(la, lb))
            out.append((str(len(lb) - same), str(len(la) - same), p))
        return out

    def _diff(self, old, new, pathspecs, renames):
        repo, wt = self._repo()
        spec = _Spec(pathspecs, self._prefix(wt))
        a = {p: e for p, e in self._flat(repo, wt, old).items() if spec.match(p)}
        b = {p: e for p, e in self._flat(repo, wt, new).items() if spec.match(p)}
        kinds = {p: "A" if p not in a else "D" if p not in b else "T" if (a[p][0] == LINK) != (b[p][0] == LINK) else "M"
                 for p in self._changes(a, b)}
        if renames:
            moved = _renames({p: a[p] for p, k in kinds.items() if k == "D"}, {p: b[p] for p, k in kinds.items() if k == "A"}, self.world.blob)
            for gone, to in moved.items():
                del kinds[gone]
                kinds[to] = "R"
        return kinds

    def diff_names(self, old, new, *pathspecs, added=False, modified=False, renames=False, quoted=False):
        wanted = ("A" if added else "") + ("M" if modified else "")
        kinds = self._diff(old, new, pathspecs, renames)
        return [_quote(p) if quoted else p for p in sorted(kinds) if not wanted or kinds[p] in wanted]

    def diff_quiet(self, old, new, *pathspecs):
        return not self._diff(old, new, pathspecs, False)

    def check_attr(self, attr, paths, source):
        repo, wt = self._find()
        sha = self._resolve(repo, wt, source) if repo else None
        flat = self._flat_of(sha) if sha in (repo.objs if repo else ()) else None
        if flat is None:
            return None
        rules = _Rules()
        for p in sorted((p for p in flat if p.rsplit("/", 1)[-1] == ".gitattributes"), key=lambda p: p.count("/")):
            rules.add(_text(self.world.blob(flat[p][1])), os.path.dirname(p), attributes=True)
        info = self.world.files.get(os.path.join(repo.common, "info", "attributes"))
        if info:
            rules.add(_text(info.data), "", attributes=True)
        prefix, out = self._prefix(wt), {}
        for path in paths:
            value = "unspecified"
            for payload in rules.hits(os.path.normpath(os.path.join(prefix, path))):
                for token in payload:
                    name, eq, val = token.lstrip("-!").partition("=")
                    if name == attr:
                        value = val if eq else "unset" if token.startswith("-") else "unspecified" if token.startswith("!") else "set"
            out[path] = value
        return out

    # The worktree.

    def _wt_files(self, wt):
        """({path: _File} of the worktree's files, nested repos and the git dir left out; the nested repos' paths)."""
        under = wt.root + "/"
        nested = {os.path.dirname(p)[len(under):] for p in (*self.world.files, *self.world.dirs)
                  if p.startswith(under) and os.path.basename(p) == ".git" and os.path.dirname(p) != wt.root}
        files = {}
        for p, f in self.world.files.items():
            if p.startswith(under):
                rel = p[len(under):]
                if rel != ".git" and not rel.startswith(".git/") and not any(rel.startswith(n + "/") for n in nested):
                    files[rel] = f
        return files, nested

    def _rules(self, repo, files):
        rules = _Rules()
        exclude = self.world.files.get(os.path.join(repo.common, "info", "exclude"))
        if exclude:
            rules.add(_text(exclude.data), "")
        for p in sorted((p for p in files if p.rsplit("/", 1)[-1] == ".gitignore"), key=lambda p: p.count("/")):
            rules.add(_text(files[p].data), os.path.dirname(p))
        return rules

    def _entry(self, f):
        return (f.mode, _hash("blob", f.data)) if f else None

    def _write(self, wt, path, entry):
        p = os.path.join(wt.root, path)
        if p in self.world.dirs:
            self.world.rmtree(p)
        self.world.put(p, self.world.blob(entry[1]), entry[0])

    def _unlink(self, wt, path):
        p = os.path.join(wt.root, path)
        if self.world.files.pop(p, None) is not None:
            self.world.prune_dirs(os.path.dirname(p), wt.root)

    def _store_tree(self, repo, flat):
        sha = self.world.store_tree(flat)
        self.world.give(repo, sha)
        return sha

    def _stage(self, repo, wt, spec):
        """`git add -A` of the paths `spec` takes."""
        files, _ = self._wt_files(wt)
        rules, matched = self._rules(repo, files), False
        for p in [p for p in wt.index if spec.match(p)]:
            matched = True
            if p in files:
                wt.index[p] = (files[p].mode, self.world.store_blob(files[p].data))
            else:
                del wt.index[p]
            wt.conflicts.discard(p)
        for p, f in files.items():
            if p not in wt.index and spec.match(p) and not rules.ignored(p):
                matched = True
                wt.index[p] = (f.mode, self.world.store_blob(f.data))
                wt.conflicts.discard(p)
        for p in [p for p in wt.conflicts if spec.match(p)]:
            matched = True
            wt.conflicts.discard(p)  # deleted while unmerged
        self.world.give(repo, self.world.store_tree(wt.index))
        return matched

    def _new_commit(self, repo, tree, parents, message):
        self.world.time += 1
        commit = _Commit(tree, tuple(parents), message, self.world.time)
        stamp = f"{NAME} <{EMAIL}> {commit.time} +0000"
        text = f"tree {tree}\n" + "".join(f"parent {p}\n" for p in parents) + f"author {stamp}\ncommitter {stamp}\n\n{message}"
        sha = _hash("commit", text.encode())
        self.world.objects.setdefault(sha, ("commit", commit))
        self.world.give(repo, sha)
        return sha

    def _checkout(self, repo, wt, new, force=False):
        """Moves the index and the files from HEAD's tree to `new`, as `git checkout` does: other local changes stay, and
        one in the way is an error. `force`: as `reset --hard`, local changes to tracked files lost."""
        head = self._head_commit(repo, wt)
        old = self._flat_of(head) if head else {}
        files, _ = self._wt_files(wt)
        if force:
            for p in set(wt.index) | set(old) | wt.conflicts:
                if p not in new:
                    self._unlink(wt, p)
            for p, e in new.items():
                if self._entry(files.get(p)) != e:
                    self._write(wt, p, e)
            wt.index, wt.conflicts = dict(new), set()
            return
        changed = self._changes(old, new)
        rules, lost = self._rules(repo, files), []
        for p in changed:
            index, here = wt.index.get(p), self._entry(files.get(p))
            if index not in (old.get(p), new.get(p)):
                lost.append(p)
            elif p in wt.index and here not in (index, new.get(p)):
                lost.append(p)
            elif p not in wt.index and here and here != new.get(p) and not rules.ignored(p):
                lost.append(p)
        if lost or wt.conflicts:
            raise VcsError("error: Your local changes to the following files would be overwritten by checkout:\n"
                           + "\n".join(lost or sorted(wt.conflicts)))
        for p in changed:
            if p in new:
                self._write(wt, p, new[p])
                wt.index[p] = new[p]
            else:
                self._unlink(wt, p)
                wt.index.pop(p, None)

    def _status(self, repo, wt, spec, renames=True):
        """{path or "old -> new": XY} of the tracked paths that changed."""
        head = self._head_commit(repo, wt)
        head = self._flat_of(head) if head else {}
        files, _ = self._wt_files(wt)
        found = {}
        for p in sorted(set(head) | set(wt.index) | wt.conflicts):
            if not spec.match(p):
                continue
            if p in wt.conflicts:
                found[p] = "UU"
                continue
            h, i = head.get(p), wt.index.get(p)
            x = " " if h == i else "A" if h is None else "D" if i is None else "M"
            here = self._entry(files.get(p))
            y = " " if i is None or here == i else "D" if here is None else "M"
            if x + y != "  ":
                found[p] = x + y
        if renames:
            moved = _renames({p: head[p] for p, s in found.items() if s[0] == "D"}, {p: wt.index[p] for p, s in found.items() if s[0] == "A"},
                             self.world.blob)
            for gone, to in moved.items():
                del found[gone]
                found[to] = ("R" + found[to][1], gone)
        return found

    def _untracked(self, repo, wt, spec, mode):
        if mode == "no":
            return []
        files, nested = self._wt_files(wt)
        rules = self._rules(repo, files)
        loose = sorted(p for p in files if p not in wt.index and spec.match(p) and not rules.ignored(p))
        shown = {n + "/" for n in nested if spec.holds_dir(n) and n not in wt.index}
        if mode == "all":
            return sorted(shown | set(loose))
        tracked_dirs = {"/".join(p.split("/")[:k]) for p in wt.index for k in range(1, p.count("/") + 1)}
        for p in loose:
            parts = p.split("/")
            dirs = ("/".join(parts[:k]) for k in range(1, len(parts)))
            shown.add(next((d + "/" for d in dirs if d not in tracked_dirs and spec.holds_dir(d)), p))
        return sorted(shown)

    def status_porcelain(self, path=None, untracked=None):
        repo, wt = self._repo(worktree=True)
        spec = _Spec([] if path is None else [path], self._prefix(wt))
        lines = []
        for p, s in self._status(repo, wt, spec).items():
            lines.append(f"{s[0]} {_quote(s[1], True)} -> {_quote(p, True)}" if isinstance(s, tuple) else f"{s} {_quote(p, True)}")
        lines += [f"?? {_quote(p, True)}" for p in self._untracked(repo, wt, spec, untracked)]
        return "".join(line + "\n" for line in lines)

    def changed_files(self, path):
        repo, wt = self._repo(worktree=True)
        spec = _Spec([path], self._prefix(wt))
        return [*((s, p) for p, s in self._status(repo, wt, spec, renames=False).items()), *(("??", p) for p in self._untracked(repo, wt, spec, "all"))]

    def grep(self, pattern, *pathspecs):
        repo, wt = self._repo(worktree=True)
        rx, prefix = _ere(pattern), self._prefix(wt)
        spec = _Spec(pathspecs, prefix, default=prefix)
        files, _ = self._wt_files(wt)
        rules = self._rules(repo, files)
        found = []
        for p in sorted(p for p in files if spec.match(p) and (p in wt.index or not rules.ignored(p))):
            data = files[p].data
            if files[p].mode == LINK or _binary(data):
                continue
            for n, line in enumerate(data.decode(errors="replace").split("\n")[:None if not data.endswith(b"\n") else -1], 1):
                if rx.search(line):
                    found.append((os.path.relpath(p, prefix or "."), n, line))
        return found

    def for_each_ref(self, prefix):
        repo, _ = self._repo()
        refs = {**repo.refs, **{k: repo.refs[v] for k, v in repo.symrefs.items() if v in repo.refs}}
        base = prefix.rstrip("/")
        return [(r, refs[r]) for r in sorted(refs) if r == base or r.startswith(base + "/") or fnmatch.fnmatchcase(r, prefix)]

    def worktree_list(self):
        repo, _ = self._repo()
        first = [(repo.common, None)] if repo.bare else [(repo.worktrees[0].root, repo.worktrees[0].head if repo.worktrees[0].head.startswith("refs/") else None)]
        linked = sorted((w for w in repo.worktrees if w.id), key=lambda w: w.root)
        return first + [(w.root, w.head if w.head.startswith("refs/") else None) for w in linked]

    # The remote.

    def _network(self, verb, retry):
        tries = len(retry_seconds()) + 1 if retry else 1
        for i in range(tries):
            self.world.attempts.append(verb)
            if self.world.lost_locks.get(verb):
                self.world.lost_locks[verb] -= 1
                if i == tries - 1:
                    raise VcsError(f"git {verb.replace('_', '-')} failed:\n{LOCK_LOST}", LOCK_LOST)
                continue
            left = self.world.outages.get(verb, 0)
            if not left:
                return
            if left > 0:
                self.world.outages[verb] = left - 1
        command = verb.replace("_", "-")
        if retry:
            raise Unreachable(f"git {command}: out of reach after retrying for {round(sum(retry_seconds()))}s:\n{NETWORK_DOWN}")
        raise VcsError(f"git {command} failed:\n{NETWORK_DOWN}", NETWORK_DOWN)

    def _reach(self, repo, remote, verb, retry):
        """The remote's repo, after a try on the network: `remote` is a remote's name or a path."""
        url = remote if "/" in remote else repo.config.get(_key(f"remote.{remote}.url"))
        try:
            if url is None:
                raise VcsError(f"fatal: '{remote}' does not appear to be a git repository\nfatal: Could not read from remote repository.")
            self._network(verb, retry)
            return self.world.repo_at(os.path.join(self.path, url))
        except VcsError as e:
            if e.detail:
                raise
            raise VcsError(f"git {verb.replace('_', '-')} failed:\n{e}", str(e)) from None

    def _advertised(self, target):
        """What the remote shows of its refs: HEAD first, then each ref by name."""
        refs = {**target.refs, **{k: target.refs[v] for k, v in target.symrefs.items() if v in target.refs}}
        head = target.refs.get(target.head if target.bare else target.worktrees[0].head)
        return ([("HEAD", head)] if head else []) + sorted(refs.items())

    def ls_remote(self, remote, *patterns, retry=True):
        repo, _ = self._repo()
        target = self._reach(repo, remote, "ls_remote", retry)
        return [(sha, ref) for ref, sha in self._advertised(target)
                if not patterns or any(fnmatch.fnmatchcase("/" + ref, "*/" + p) for p in patterns)]

    @staticmethod
    def _refspec(spec, push=False):
        force, spec = spec.startswith("+"), spec.lstrip("+")
        src, sep, dst = spec.partition(":")
        if not sep and push:
            dst = src
        return force, src, dst

    @staticmethod
    def _mapped(src, dst, ref):
        """Where the refspec `src:dst` puts `ref`, None when it doesn't take it."""
        if "*" not in src:
            return dst if ref == src else None
        pre, post = src.split("*", 1)
        if ref.startswith(pre) and ref.endswith(post) and len(ref) >= len(pre) + len(post):
            return dst.replace("*", ref[len(pre):len(ref) - len(post)])
        return None

    def _configured(self, repo, remote):
        spec = repo.config.get(_key(f"remote.{remote}.fetch")) if "/" not in remote else None
        return [self._refspec(spec)] if spec else []

    def _update_ref(self, repo, ref, sha, force):
        """A local ref moved by a fetch; git's complaint when it can't be."""
        if ref.startswith("refs/heads/") and any(w.head == ref for w in repo.worktrees):
            return f"fatal: refusing to fetch into branch '{ref}' checked out"
        if conflict := _df_conflict(repo.refs, ref):
            return f"error: {conflict}"
        old = repo.refs.get(ref)
        if old and old != sha and not force and old not in self._ancestors(sha):
            return f" ! [rejected] -> {ref} (non-fast-forward)"
        repo.refs[ref] = sha
        return None

    def fetch(self, remote, *refs, retry=True, fetch_head=True):
        repo, wt = self._repo()
        target = self._reach(repo, remote, "fetch", retry)
        shown = dict(self._advertised(target))
        configured = self._configured(repo, remote)
        wanted = []  # (sha, local ref or None, force, for FETCH_HEAD)
        if not refs:
            for force, src, dst in configured:
                wanted += [(sha, self._mapped(src, dst, ref), force, True) for ref, sha in shown.items()
                           if ref != "HEAD" and self._mapped(src, dst, ref)]
            if not configured and "HEAD" in shown:
                wanted.append((shown["HEAD"], None, False, True))
        for spec in refs:
            force, src, dst = self._refspec(spec)
            if dst and not dst.startswith("refs/"):
                dst = f"refs/heads/{dst}"
            if "*" in src:
                wanted += [(sha, self._mapped(src, dst, ref), force, True) for ref, sha in shown.items() if self._mapped(src, dst, ref)]
                continue
            if re.fullmatch(r"[0-9a-f]{40}", src):
                ref, sha = None, src if src in target.objs else None
            else:
                ref = next((r for r in (src, f"refs/{src}", f"refs/tags/{src}", f"refs/heads/{src}", f"refs/remotes/{src}", f"refs/remotes/{src}/HEAD")
                            if r in shown), None)
                sha = shown.get(ref)
            if sha is None:
                raise VcsError(f"git fetch failed:\nfatal: couldn't find remote ref {src}", f"fatal: couldn't find remote ref {src}")
            wanted.append((sha, dst or None, force, True))
            if ref and not dst:  # git keeps the remote-tracking ref of what it fetched by name up to date
                wanted += [(sha, self._mapped(cs, cd, ref), cf, False) for cf, cs, cd in configured if self._mapped(cs, cd, ref)]
        errors = []
        for sha, ref, force, _ in wanted:
            self.world.give(repo, sha)
            if ref and (failed := self._update_ref(repo, ref, sha, force)):
                errors.append(failed)
        if fetch_head:
            fetched = [sha for sha, _, _, listed in wanted if listed]
            if wt:
                wt.fetch_head = fetched
            else:
                repo.fetch_head = fetched
        if errors:
            raise VcsError("git fetch failed:\n" + "\n".join(errors), "\n".join(errors))

    def push(self, remote, refspec, lease=None, retry=True):
        repo, wt = self._repo()
        force, src, dst = self._refspec(refspec, push=True)
        sha = src_ref = None
        if src:
            sha = self._resolve(repo, wt, src)
            if sha not in repo.objs:
                raise VcsError(f"error: src refspec {src} does not match any")
            head = self._head(repo, wt) if src == "HEAD" else None
            src_ref = head if head and head.startswith("refs/") else src if src.startswith("refs/") else (
                f"refs/heads/{src}" if f"refs/heads/{src}" in repo.refs else None)
        target = self._reach(repo, remote, "push", retry)
        if not dst.startswith("refs/"):
            known = [r for r in (f"refs/heads/{dst}", f"refs/tags/{dst}") if r in target.refs]
            if known:
                dst = known[0]
            elif src_ref and src_ref.startswith("refs/heads/"):
                dst = f"refs/heads/{dst}"
            else:
                raise VcsError(f"error: The destination you provided is not a full refname (i.e., starting with \"refs/\"): {dst}")
        if dst.count("/") < 2 or _bad_ref_name(dst):
            raise VcsError(f" ! [remote rejected] -> {dst} (funny refname)")
        current = target.refs.get(dst)
        if lease:
            if (target.refs.get(lease[0]) or "") != (lease[1] or ""):
                raise VcsError(f" ! [rejected] -> {dst} (stale info)")
            force = True
        if sha is None:
            target.refs.pop(dst, None)  # a full ref that is gone already: git only warns
        elif current != sha:
            if conflict := _df_conflict(target.refs, dst):
                raise VcsError(f" ! [remote rejected] -> {dst} (failed to update ref)\nerror: {conflict}")
            if current and not force and (current not in repo.objs or current not in self._ancestors(sha)):
                raise VcsError(f" ! [rejected] -> {dst} ({'non-fast-forward' if current in repo.objs else 'fetch first'})")
            if dst.startswith("refs/heads/") and self.world.objects[sha][0] != "commit":
                raise VcsError(f" ! [remote rejected] -> {dst} (not a commit)")
            if any(w.head == dst for w in target.worktrees):
                raise VcsError(f" ! [remote rejected] -> {dst} (branch is currently checked out)")
            self.world.give(target, sha)
            target.refs[dst] = sha
        for _, cs, cd in self._configured(repo, remote):
            if tracking := self._mapped(cs, cd, dst):
                if sha is None:
                    repo.refs.pop(tracking, None)
                elif not _df_conflict(repo.refs, tracking):
                    repo.refs[tracking] = sha

    def delete_remote_branch(self, remote, branch):
        with contextlib.suppress(VcsError, Unreachable):
            self.push(remote, f":refs/heads/{branch}", retry=False)

    # Changes to the repo.

    def worktree_add(self, path, rev=None, branch=None):
        repo, _ = self._repo()
        p, w = self._at(path), self.world
        known = next((x for x in repo.worktrees if x.root == p), None)
        if known:
            raise VcsError(f"fatal: '{p}' is a missing but already registered worktree;\nuse 'add -f' to override, or 'prune' or 'remove' to clear")
        if p in w.files or w.has_children(p):
            raise VcsError(f"fatal: '{p}' already exists")
        locked = {x.head: x.root for x in repo.worktrees}
        if branch is None:
            head = self._commit(repo, None, rev or "HEAD") if rev else self._head_commit(repo, self._find()[1])
        else:
            ref = f"refs/heads/{branch}"
            if ref in locked:
                raise VcsError(f"fatal: '{branch}' is already used by worktree at '{locked[ref]}'")
            if rev is not None:
                repo.refs[ref] = self._commit(repo, None, rev)
            elif ref not in repo.refs:
                tracking = [r for r in repo.refs if r.startswith("refs/remotes/") and r.split("/", 3)[-1] == branch]
                if len(tracking) != 1:
                    raise VcsError(f"fatal: invalid reference: {branch}")
                repo.refs[ref] = repo.refs[tracking[0]]
            head = ref
        ids = {x.id for x in repo.worktrees}
        wid = next(name for name in (os.path.basename(p) + (str(n) if n else "") for n in range(len(ids) + 1)) if name not in ids)
        wt = _Worktree(p, wid, head)
        repo.worktrees.append(wt)
        w.roots[p] = (repo, wt)
        w.mkdirs(os.path.join(repo.common, "worktrees", wid))
        w.put(os.path.join(p, ".git"), f"gitdir: {repo.common}/worktrees/{wid}\n".encode())
        commit = repo.refs.get(head) if head.startswith("refs/") else head
        self._checkout(repo, wt, self._flat_of(commit) if commit else {}, force=True)

    def _drop_worktree(self, repo, wt):
        repo.worktrees.remove(wt)
        self.world.roots.pop(wt.root, None)
        self.world.rmtree(wt.root)
        self.world.rmtree(os.path.join(repo.common, "worktrees", wt.id))

    def worktree_remove(self, path, force=True):
        repo, _ = self._repo()
        p = self._at(path)
        wt = next((x for x in repo.worktrees if x.root == p), None)
        if wt is None or wt.id is None:
            if force:
                return
            raise VcsError(f"fatal: '{p}' is {'a main' if wt else 'not a'} working tree")
        if not force and p in self.world.dirs:
            spec = _Spec([])
            if self._status(repo, wt, spec) or self._untracked(repo, wt, spec, "all"):
                raise VcsError(f"fatal: '{p}' contains modified or untracked files, use --force to delete it")
        self._drop_worktree(repo, wt)

    def worktree_prune(self):
        repo, _ = self._find()
        for wt in [x for x in (repo.worktrees if repo else []) if x.id and os.path.join(x.root, ".git") not in self.world.files]:
            self._drop_worktree(repo, wt)

    def commit_all(self, message, path, verify=True):
        repo, wt = self._repo(worktree=True)
        spec = _Spec([path], self._prefix(wt))
        if not self._stage(repo, wt, spec):
            raise VcsError(f"fatal: pathspec '{path}' did not match any files")
        head = self._head_commit(repo, wt)
        if wt.conflicts:
            raise VcsError("error: Committing is not possible because you have unmerged files.")
        if wt.index == (self._flat_of(head) if head else {}):
            raise VcsError("nothing to commit, working tree clean")
        lines = []
        for line in (line.rstrip() for line in message.split("\n")):
            if line or (lines and lines[-1]):
                lines.append(line)
        while lines and not lines[-1]:
            lines.pop()
        if not lines:
            raise VcsError("Aborting commit due to empty commit message.")
        sha = self._new_commit(repo, self._store_tree(repo, wt.index), (head,) if head else (), "\n".join(lines) + "\n")
        self._set_head(repo, wt, sha)
        wt.made.insert(0, sha)

    def commits_made(self):
        return list(self._repo(worktree=True)[1].made)

    def checkout_paths(self, rev, *paths):
        repo, wt = self._repo(worktree=True)
        flat, prefix = self._flat(repo, wt, rev), self._prefix(wt)
        hits = []
        for path in paths:
            spec = _Spec([path], prefix)
            found = [p for p in flat if spec.match(p)]
            if not found:
                raise VcsError(f"error: pathspec '{path}' did not match any file(s) known to git")
            hits += found
        for p in hits:
            self._write(wt, p, flat[p])
            wt.index[p] = flat[p]
            wt.conflicts.discard(p)

    def rm_cached(self, path):
        repo, wt = self._find()
        if wt is not None:
            p = os.path.normpath(os.path.join(self._prefix(wt), path))
            wt.index.pop(p, None)  # a directory would need -r: git leaves it, and so does this

    def merge_ff_only(self, rev):
        repo, wt = self._repo(worktree=True)
        target, head = self._commit(repo, wt, rev), self._head_commit(repo, wt)
        if head and target in self._ancestors(head):
            return
        if head and head not in self._ancestors(target):
            raise VcsError("fatal: Not possible to fast-forward, aborting.")
        self._checkout(repo, wt, self._flat_of(target))
        self._set_head(repo, wt, target)

    def switch_create(self, branch, start=None, force=False):
        repo, wt = self._repo(worktree=True)
        ref = f"refs/heads/{branch}"
        if ref in repo.refs and not force:
            raise VcsError(f"fatal: a branch named '{branch}' already exists")
        # git 2.43 lets `switch -C` move a branch another worktree has checked out, so the contract doesn't pin it;
        # this refuses, as `branch -f` and `worktree add -B` do
        other = next((x for x in repo.worktrees if x.head == ref and x is not wt), None)
        if other:
            raise VcsError(f"fatal: '{branch}' is already used by worktree at '{other.root}'")
        if _bad_ref_name(ref) or (conflict := _df_conflict(repo.refs, ref)) and ref not in repo.refs:
            raise VcsError(f"fatal: cannot create branch '{branch}'")
        commit = self._commit(repo, wt, start) if start else self._head_commit(repo, wt)
        if commit:
            self._checkout(repo, wt, self._flat_of(commit))
            repo.refs[ref] = commit
        wt.head = ref

    def branch_force(self, branch, rev):
        repo, wt = self._repo()
        ref = f"refs/heads/{branch}"
        user = next((x for x in repo.worktrees if x.head == ref), None)
        if user:
            raise VcsError(f"fatal: cannot force update the branch '{branch}' used by worktree at '{user.root}'")
        if conflict := _df_conflict(repo.refs, ref):
            raise VcsError(f"error: {conflict}")
        repo.refs[ref] = self._commit(repo, wt, rev)

    def branch_delete(self, branch):
        repo, _ = self._find()
        ref = f"refs/heads/{branch}"
        if repo and not any(x.head == ref for x in repo.worktrees):
            repo.refs.pop(ref, None)

    def reset_hard(self, rev="HEAD"):
        repo, wt = self._repo(worktree=True)
        commit = self._commit(repo, wt, rev)
        self._checkout(repo, wt, self._flat_of(commit), force=True)
        self._set_head(repo, wt, commit)

    def clean(self, path):
        repo, wt = self._repo(worktree=True)
        spec = _Spec([path], self._prefix(wt))
        files, nested = self._wt_files(wt)
        rules = self._rules(repo, files)
        for p in files:
            if p not in wt.index and spec.match(p) and not rules.ignored(p):
                del self.world.files[os.path.join(wt.root, p)]
        under = wt.root + "/"
        for d in sorted((d for d in self.world.dirs if d.startswith(under)), key=len, reverse=True):
            rel = d[len(under):]
            if (spec.holds_dir(rel) and rel != ".git" and not rel.startswith(".git/") and not any(rel == n or rel.startswith(n + "/") for n in nested)
                    and not self.world.has_children(d)):
                self.world.dirs.discard(d)

    def mktree(self):
        repo, _ = self._repo()
        return self._store_tree(repo, {})

    def commit_tree(self, tree, message):
        repo, wt = self._repo()
        sha = self._resolve(repo, wt, tree)
        if sha not in repo.objs or self.world.objects[sha][0] != "tree":
            raise VcsError(f"fatal: {tree} is not a valid 'tree' object")
        return self._new_commit(repo, sha, (), message + "\n")

    def update_ref(self, ref, commit):
        repo, wt = self._repo()
        sha = self._resolve(repo, wt, commit)
        if sha not in repo.objs:
            raise VcsError(f"fatal: {commit}: not a valid SHA1")
        if ref == "HEAD":
            self._set_head(repo, wt, sha)
            return
        if _bad_ref_name(ref) or not ref.startswith("refs/"):
            raise VcsError(f"fatal: update_ref failed for ref '{ref}': refusing to update ref with bad name '{ref}'")
        if conflict := _df_conflict(repo.refs, ref):
            raise VcsError(f"fatal: update_ref failed for ref '{ref}': {conflict}")
        if ref.startswith("refs/heads/") and self.world.objects[sha][0] != "commit":
            raise VcsError(f"fatal: update_ref failed for ref '{ref}': trying to write non-commit object {sha} to branch '{ref}'")
        repo.refs[ref] = sha


# --- the hosting service ------------------------------------------------------------------


class FakeHost:
    """`sdd.ports.Host` with PRs in memory, on the bare repo `remote` (a `Vcs`). A merge lands through the `Vcs` protocol
    alone (a worktree of the remote at the base, a squash of the head, a commit, a ref update), so the host works on a
    `FakeVcs` and on a `GitVcs` alike. Merges are squashes: GitHub's other methods aren't modelled.

    What a test sets: `check(pr, name, state)` (a required check, "pending", "success" or "failure"), `hold(pr)` (a merge
    waits, as for a merge queue), `close(pr)`, and `outage(verb, attempts)` on a method's name (as `World.outage`). A merge
    asked for while it can't go yet waits ("waiting") when the host merges automatically, and lands on `settle()`,
    which stands for GitHub doing so on its own."""

    def __init__(self, remote, merge_method="squash", auto_merge=False, up_to_date=False, delete_branch=False, scratch=None):
        if merge_method != "squash":
            raise ValueError(f"FakeHost merges by squash only, not {merge_method}")
        self.remote = remote
        self.auto_merge, self.up_to_date, self.delete_branch = auto_merge, up_to_date, delete_branch
        self.scratch = scratch or remote.path.rstrip(os.sep) + ".merging"
        self.prs, self.next_comment, self.landed = {}, 1001, []  # landed: the numbers of the PRs merged, in order
        self.outages, self.calls = {}, []

    # What a test sets.

    def outage(self, verb, attempts=-1):
        self.outages[verb] = attempts

    def restore(self, verb=None):
        if verb is None:
            self.outages.clear()
        else:
            self.outages.pop(verb, None)

    def check(self, pr, name, state):
        self._pr(pr)["checks"][name] = state

    def hold(self, pr, held=True):
        self._pr(pr)["held"] = held

    def close(self, pr):
        self._pr(pr)["state"] = "closed"

    def land(self, pr):
        """Lands a PR now, whatever it waits on: the merge queue taking it."""
        self._land(self._pr(pr))

    def settle(self):
        """Lands each PR waiting to merge that can now: the numbers of those that did."""
        landed = []
        for p in self.prs.values():
            if p["state"] == "open" and p["auto"] and not p["held"] and self._state(p) == "waiting" and not self._pending(p):
                self._land(p)
                landed.append(p["number"])
        return landed

    # The protocol.

    def _call(self, verb, pr=None):
        for _ in range(len(retry_seconds()) + 1):
            self.calls.append(verb)
            left = self.outages.get(verb, 0)
            if not left:
                return self._pr(pr) if pr is not None else None
            if left > 0:
                self.outages[verb] = left - 1
        raise Unreachable(f"gh {verb}: out of reach after retrying for {round(sum(retry_seconds()))}s:\nerror connecting to api.github.com")

    def _pr(self, pr):
        number = int(str(pr).rstrip("/").rsplit("/", 1)[-1])
        if number not in self.prs:
            raise Error(f"no pull requests found for {pr}")
        return self.prs[number]

    def _tip(self, branch):
        return self.remote.rev_parse(f"refs/heads/{branch}", check=False)

    def _pending(self, p):
        return [n for n, s in p["checks"].items() if s == "pending"]

    def _state(self, p):
        if p["state"] != "open":
            return p["state"]
        head, base = self._tip(p["head"]), self._tip(p["base"])
        if head is None:
            p["state"] = "closed"  # as GitHub closes a PR whose branch is deleted
            return "closed"
        tree, conflicts = self.remote.merge_tree(base, head)
        if tree is None or conflicts:
            return "conflict"
        failed = [n for n, s in p["checks"].items() if s == "failure"]
        if failed:
            return f"failed {', '.join(failed)}"
        if self.up_to_date and not self.remote.merge_base_is_ancestor(base, head):
            return "behind"
        return "waiting" if p["auto"] else "open"

    def _land(self, p):
        remote = self.remote
        remote.worktree_add(self.scratch, f"refs/heads/{p['base']}")
        try:
            wt = remote.for_path(self.scratch)
            wt.merge_squash(f"refs/heads/{p['head']}")
            if wt.status_porcelain(untracked="no").strip():
                wt.commit_all(f"{p['title']} (#{p['number']})", ".")
            remote.update_ref(f"refs/heads/{p['base']}", wt.rev_parse("HEAD"))
            p["merged"] = wt.rev_parse("HEAD")
        finally:
            remote.worktree_remove(self.scratch)
        p["state"], p["auto"] = "merged", False
        self.landed.append(p["number"])
        if self.delete_branch:
            remote.branch_delete(p["head"])

    def pr_create(self, base, head, title, body):
        self._call("pr_create")
        if self._tip(head) is None or self._tip(base) is None:
            raise Error(f"pull request create failed: Head sha can't be blank, Base sha can't be blank ({base} <- {head})")
        if self.pr_find_quietly(head):
            raise Error(f'a pull request for branch "{head}" into branch "{base}" already exists')
        if self.remote.merge_base_is_ancestor(self._tip(head), self._tip(base)):
            raise Error(f"pull request create failed: No commits between {base} and {head}")
        number = len(self.prs) + 1
        self.prs[number] = {"number": number, "base": base, "head": head, "title": title, "body": body, "state": "open", "auto": False,
                            "held": False, "checks": {}, "approvals": [], "comments": [], "draft": False, "merged": None}
        return f"https://example.com/o/r/pull/{number}"

    def pr_find_quietly(self, branch, which=None):
        left_out = ("merged",) if which else ("merged", "closed")
        return [n for n, p in sorted(self.prs.items()) if p["head"] == branch and self._state(p) not in left_out]

    def pr_find(self, branch, which=None):
        self._call("pr_find")
        if which not in (None, "unmerged"):
            raise Error(f"pr-find takes `unmerged` after the branch, not {which!r}")
        return self.pr_find_quietly(branch, which)

    def pr_body(self, pr):
        return self._call("pr_body", pr)["body"]

    def pr_state(self, pr):
        return self._state(self._call("pr_state", pr))

    def pr_merge(self, pr, head=None):
        p = self._call("pr_merge", pr)
        state = self._state(p)
        if state in ("merged", "closed"):
            raise Error(f"Pull request #{p['number']} is {state}")
        if head and head != self._tip(p["head"]):
            raise Error("Head branch was modified. Review and try the merge again.")
        if state == "conflict" or state == "behind" or state.startswith("failed"):
            raise Error(f"Pull request #{p['number']} is not mergeable: {state}")
        if p["held"] or self._pending(p):
            if not self.auto_merge:
                raise Error(f"Pull request #{p['number']} is not mergeable: the base branch policy prohibits the merge")
            p["auto"] = True
            return
        self._land(p)

    def pr_cancel_merge(self, pr):
        self._call("pr_cancel_merge", pr)["auto"] = False

    def pr_ready(self, pr):
        self._call("pr_ready", pr)["draft"] = False

    def pr_approve(self, pr):
        p = self._call("pr_approve", pr)
        p["approvals"].append(self._tip(p["head"]))

    def comment_post(self, pr, body):
        p = self._call("comment_post", pr)
        cid, self.next_comment = self.next_comment, self.next_comment + 1
        p["comments"].append({"id": cid, "body": body})
        return cid

    def comment_list(self, pr):
        return [dict(c) for c in self._call("comment_list", pr)["comments"]]

    def comment_get(self, pr, comment_id):
        found = [c for c in self._call("comment_get", pr)["comments"] if c["id"] == int(comment_id)]
        if not found:
            raise Error(f"comment {comment_id} not found")
        return dict(found[0])


# --- an orchestrated run's state -----------------------------------------------------------


class RunsRegistry:
    """The files of every `MemoryStore`, by the directory a `FileStore` would keep them in, so runs under one directory see
    each other as sibling runs. `clock` gives the `mtime`s: a counter by default, the simulation's clock in DST."""

    def __init__(self, clock=None):
        self.files = {}  # (run dir, name) -> (text, mtime)
        self.logs = {}  # agent log path -> text
        self.dirs = set()
        self.locks = {}
        ticks = iter(range(1_700_000_000, 1 << 62))
        self.clock = clock or (lambda: float(next(ticks)))


class MemoryStore:
    """`sdd.ports.Store` in a `RunsRegistry`. Every `write()` is serialized as `FileStore` writes it, and every `read()`
    parsed back, so data a file can't hold fails here as it would there. `locked()` isn't reentrant, like an `flock`
    taken twice by one process, but fails instead of hanging."""

    def __init__(self, registry, path):
        self.registry = registry
        self.dir = os.path.normpath(path)
        self.name = os.path.basename(self.dir)
        registry.dirs.add(self.dir)

    def _put(self, name, text):
        self.registry.files[(self.dir, name)] = (text, self.registry.clock())

    @contextlib.contextmanager
    def locked(self):
        lock, owner = self.registry.locks.setdefault(self.dir, [threading.Lock(), None])
        if owner == threading.get_ident():
            raise RuntimeError(f"{self.dir}: locked again by the thread holding it, which an flock would wait on for ever")
        with lock:
            self.registry.locks[self.dir][1] = threading.get_ident()
            try:
                yield
            finally:
                self.registry.locks[self.dir][1] = None

    def read(self, name, default=None):
        found = self.registry.files.get((self.dir, name))
        return default if found is None else json.loads(found[0])

    def write(self, name, data):
        self._put(name, json.dumps(data, indent=1))

    def read_text(self, name):
        found = self.registry.files.get((self.dir, name))
        return None if found is None else found[0]

    def write_text(self, name, text):
        self._put(name, text)

    def remove(self, name):
        self.registry.files.pop((self.dir, name), None)

    def drop(self):
        under = self.dir + os.sep
        self.registry.dirs -= {d for d in self.registry.dirs if d == self.dir or d.startswith(under)}
        for key in [k for k in self.registry.files if k[0] == self.dir or k[0].startswith(under)]:
            del self.registry.files[key]
        for path in [p for p in self.registry.logs if p.startswith(under)]:
            del self.registry.logs[path]

    def mtime(self, name):
        found = self.registry.files.get((self.dir, name))
        return None if found is None else found[1]

    def control(self):
        with self.locked():
            return self.read("control.json", {}) or {}

    def update_control(self, fn):
        with self.locked():
            data = self.read("control.json", {}) or {}
            fn(data)
            self.write("control.json", data)

    def agent_log_path(self, name):
        return os.path.join(self.dir, "agents", name)

    def agent_log_size(self, path):
        text = self.registry.logs.get(path)
        return None if text is None else len(text.encode())

    def append_agent_log(self, path, text):
        """What an agent writes to its log."""
        self.registry.logs[path] = self.registry.logs.get(path, "") + text

    def agent_log(self, path):
        return self.registry.logs.get(path)

    def sibling_runs(self):
        return self.runs().states()

    def runs(self):
        return MemoryRuns(self.registry, os.path.dirname(self.dir))


class MemoryRuns:
    """`sdd.ports.Runs` in a `RunsRegistry`: the `MemoryStore`s under `base`."""

    def __init__(self, registry, base):
        self.registry, self.base = registry, os.path.normpath(base)

    def store(self, name):
        return MemoryStore(self.registry, os.path.join(self.base, name) if name else self.base)

    def names(self):
        files = self.registry.files
        found = [(files[(d, "run.json")][1], os.path.basename(d)) for d in self.registry.dirs
                 if os.path.dirname(d) == self.base and (d, "run.json") in files]
        return [n for _, n in sorted(found)]

    def states(self):
        files = self.registry.files
        runs = []
        for name in [None, *self.names()]:
            key = (os.path.join(self.base, name) if name else self.base, "run.json")
            if key in files:
                with contextlib.suppress(ValueError):
                    runs.append((name, json.loads(files[key][0]) or {}))
        return runs

    def entries(self):
        # A store's directory holds `agents/`, as a `FileStore` makes it; files stored as "agents/<log>" are under it.
        dirs = {os.path.basename(d) for d in self.registry.dirs if os.path.dirname(d) == self.base}
        if self.base in self.registry.dirs:
            dirs.add("agents")
        files = {n.split("/", 1)[0] for d, n in self.registry.files if d == self.base and "/" not in n}
        return sorted([(n, True) for n in dirs] + [(n, False) for n in files - dirs])
