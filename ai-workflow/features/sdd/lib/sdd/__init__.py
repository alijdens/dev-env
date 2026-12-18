"""The `sdd` CLI's code, for Python callers too: open a `Project` on a `Vcs` and query its `snapshot()`, or run a command
in process with `sdd.cli.invoke()`. Standard library only (adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin)."""
from .errors import EXIT_UNREACHABLE, Error, Unreachable
from .ports import FileStore, GitHubHost, GitVcs, Host, Store, Vcs, VcsError
from .project import Graph, Idea, Loaded, Project, Question, Record, RevProject, Snapshot, Spec, Task

__all__ = ["EXIT_UNREACHABLE", "Error", "FileStore", "GitHubHost", "GitVcs", "Graph", "Host", "Idea", "Loaded", "Project", "Question", "Record",
           "RevProject", "Snapshot", "Spec", "Store", "Task", "Unreachable", "Vcs", "VcsError"]
