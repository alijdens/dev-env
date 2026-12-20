"""One operation on the repo's hosting service, as `sdd host` runs it (hosting.md)."""
import dataclasses
import os
from typing import Any

from ..errors import Error

# Each verb's arguments; a trailing `?` marks an optional one.
HOST_VERBS = {
    "pr-create": ("base", "head", "title", "body-file"),
    "pr-find": ("branch", "unmerged?"),
    "pr-body": ("pr",),
    "pr-state": ("pr",),
    "pr-merge": ("pr", "head?"),
    "pr-cancel-merge": ("pr",),
    "pr-ready": ("pr",),
    "pr-approve": ("pr",),
    "comment-post": ("pr", "file"),
    "comment-list": ("pr",),
    "comment-get": ("pr", "id"),
}


def verb_usage(verb):
    return " ".join(f"[{n[:-1]}]" if n.endswith("?") else f"<{n}>" for n in HOST_VERBS[verb])


def body_text(vcs, path):
    """The text of a PR or comment body at `path`, relative to `vcs`, byte for byte: the host writes it back the same way."""
    try:
        with open(os.path.join(vcs.path, path), encoding="utf-8", errors="surrogateescape", newline="") as f:
            return f.read()
    except OSError as e:
        raise Error(f"can't read {path}: {e.strerror}") from None


@dataclasses.dataclass(frozen=True)
class Hosted:
    verb: str
    value: Any  # what the host's method returned: a str, a list (pr-find's PRs, comment-list's comments), a dict or None


def host(host, vcs, verb, operands=()):
    """Runs `verb` on `host` with `operands`, a body file's path read relative to `vcs`."""
    names = HOST_VERBS[verb]
    if not len([n for n in names if not n.endswith("?")]) <= len(operands) <= len(names):
        raise Error(f"sdd host {verb} takes {verb_usage(verb)}")
    if names[-1] in ("body-file", "file"):
        operands = [*operands[:-1], body_text(vcs, operands[-1])]
    return Hosted(verb, getattr(host, verb.replace("-", "_"))(*operands))
