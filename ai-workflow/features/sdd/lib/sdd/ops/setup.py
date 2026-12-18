"""Setting a repo up for the task workflow."""
import os
import re

from ..errors import Error
from ..project import ADR, AGENT_FILES, LOCAL_KEY, Project, check_areas, read_marker, resolve
from .common import Outcome
from .settings import SECTION_FOOTER, SECTION_HEADER, format_section, hosting_lines, tooling_url


def update_agent_file(repo, name, data_path, settings):
    content = repo.read_file(name) if repo.is_file(name) else ""
    new_section = format_section(tooling_url(repo), data_path, hosting_lines(content, **settings))
    if SECTION_HEADER in content and SECTION_FOOTER in content:
        pattern = re.compile(rf"{re.escape(SECTION_HEADER)}.*?{re.escape(SECTION_FOOTER)}\n?", re.S)
        updated = pattern.sub(new_section, content)
    else:
        sep = "\n\n" if content and not content.endswith("\n\n") else ("\n" if content and not content.endswith("\n") else "")
        updated = content + sep + new_section
    repo.write_file(name, updated)


def init(vcs, code_repo, data_dir=None, path=None, local=False, agent_file=None, host_name=None, merge_method=None, auto_merge=None,
         model_default=None, model_light=None, model_stronger=None, review_area=(), push_dropped=None):
    """Sets the task workflow up: the layout at `data_dir` alone; with `local`, the data at `path` outside the repo, in
    its git config; else the data at `path` in the repo, with the agent file's section recording it and the settings."""
    models = {"default": model_default, "light": model_light, "stronger": model_stronger}
    hosting = host_name or merge_method or auto_merge or any(models.values()) or review_area or push_dropped
    notes = []
    if review_area and list(review_area) != ["none"]:
        if "none" in review_area:
            raise Error("--review-area takes areas, or `none` alone to drop the line")
        check_areas(review_area)
        slashed = [a for a in review_area if "" in a.split("/")]
        if slashed:
            raise Error(f"invalid review area {slashed[0]!r}: with a leading, trailing or doubled `/` it would cover nothing")
    if data_dir:
        if path or local or agent_file or hosting:
            raise Error("--dir only creates the layout; to configure a repo use `sdd init [--local] <path>`")
        root = resolve(vcs, data_dir)
    elif local:
        if agent_file or hosting:
            raise Error("--agent-file, --host, --merge-method, --auto-merge, --model-*, --review-area and --push-dropped only apply to shared mode")
        current = code_repo.local_config(LOCAL_KEY)
        path = path or current
        if not path:
            raise Error("--local needs a path for the data, e.g. ~/task-data/<project>")
        root = resolve(vcs, path)
        code_repo.set_local_config(LOCAL_KEY, root)
        notes.append(f"{'updated' if current else 'set'} `git config --local {LOCAL_KEY} {root}`")
    else:
        marker, marker_file = read_marker(code_repo)
        path = path or marker or "docs"
        root = os.path.normpath(os.path.join(code_repo.path, path))
    proj = Project(vcs, root)
    vcs.make_dir(os.path.join(root, ADR.dir))
    proj.ensure_dirs()
    if not local and not data_dir:
        # Keep the section where it already is unless told otherwise; a repo with both files
        # gets it in AGENTS.md, which CLAUDE.md can pull in with an `@AGENTS.md` line.
        name = agent_file or marker_file or next((n for n in AGENT_FILES if code_repo.is_file(n)), AGENT_FILES[0])
        if marker_file and name != marker_file:
            raise Error(f"the `sdd:` line already lives in {marker_file}; remove its section before moving it to {name}")
        update_agent_file(code_repo, name, path, {"host_name": host_name, "merge_method": merge_method, "auto_merge": auto_merge,
                                                  "models": models, "review_area": review_area, "push_dropped": push_dropped})
        notes.append(f"{'updated' if marker else 'added'} task workflow instructions and `sdd: {path}` in {os.path.join(code_repo.path, name)}")
        if name == "AGENTS.md" and not code_repo.is_file("CLAUDE.md"):
            notes.append("note: Claude Code only loads CLAUDE.md; add one containing `@AGENTS.md` if the repo is used with it")
    return Outcome(tuple(notes))
