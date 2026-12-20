"""Where variables are looked up: the environment and the env files of the working directory."""
import fnmatch
import glob
import os
from typing import NamedTuple, Optional

from .config import load_config
from .envfile import read_env_file
from .errors import SecretsError

MAX_ENV_FILES = 50


class Source(NamedTuple):
    label: str
    values: Optional[dict]  # None when unreadable, and `error` says why
    error: Optional[str]


def common_env_files(base=".", limit=MAX_ENV_FILES):
    files = load_config()["files"]
    patterns = files["include"] if base == "." else [os.path.join(glob.escape(base), p) for p in files["include"]]
    found = sorted({path for pattern in patterns for path in glob.glob(pattern)})
    chosen = []
    for path in found:
        if len(chosen) == limit:
            break  # a directory of thousands of .env.N files isn't stat'ed and opened one by one
        if os.path.isfile(path) and not any(fnmatch.fnmatch(os.path.basename(path), x) for x in files["exclude"]):
            chosen.append(path)
    return chosen


def load_sources(files=(), env_only=False):
    """The sources chosen by `files` and `env_only` (both: the environment and those files), or by default the environment
    and the common env files; and whether those defaults had no file."""
    paths = files or ([] if env_only else common_env_files())
    sources = []
    if env_only or not files:
        sources.append(Source("env", dict(os.environ), None))
    for path in paths:
        try:
            sources.append(Source(path, read_env_file(path), None))
        except SecretsError as e:
            sources.append(Source(path, None, str(e)))
    return sources, not paths and not env_only


def find(name, sources):
    """The labels of the sources where `name` is set, and of those where it is defined but empty."""
    readable = [source for source in sources if source.values is not None]
    return (
        [source.label for source in readable if source.values.get(name)],
        [source.label for source in readable if source.values.get(name) == ""],
    )


def get_value(name, sources):
    for source in sources:
        if source.error:
            raise SecretsError(source.error)
    labels = ", ".join(source.label for source in sources)
    found = {source.label: source.values[name] for source in sources if source.values.get(name)}
    if not found:
        state = "empty" if any(name in source.values for source in sources) else "not set"
        raise SecretsError(f"{name} is {state} in {labels}")
    if len(set(found.values())) > 1:
        raise SecretsError(f"{name} has different values in {', '.join(found)}; choose one with --env or --file PATH")
    return next(iter(found.values()))
