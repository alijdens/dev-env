"""The repo's settings, which setup records in its agent file's task workflow section."""
import re

from ..errors import Error
from ..ports import HOSTS
from ..project import AGENT_FILES, check_areas, try_toplevel
from .common import HERE, REMOTE

HOST_RE = re.compile(r"^sdd-host:\s*(\S+)\s*$", re.M)
MERGE_RE = re.compile(r"^sdd-merge:\s*(\S+)((?:[ \t]+\S+)*)[ \t]*$", re.M)
MERGE_METHODS = ("squash", "merge", "rebase")
MODELS_RE = re.compile(r"^sdd-models:[ \t]*(.*?)[ \t]*$", re.M)
MODEL_SLOTS = ("default", "light", "stronger")
REVIEW_AREAS_RE = re.compile(r"^sdd-review-areas:[ \t]*(.*?)[ \t]*$", re.M)
PUSH_DROPPED_RE = re.compile(r"^sdd-push-dropped:[ \t]*(.*?)[ \t]*$", re.M)
# What a run pushes of a dropped task's work (orchestrating.md, "Dropped tasks"); the first is the built-in default.
PUSH_DROPPED = ("committed", "all", "none")
SECTION_HEADER = "<!-- sdd:start -->"
SECTION_FOOTER = "<!-- sdd:end -->"


def agent_files_text(vcs):
    """The agent files of the checkout `vcs` is in, where setup records the repo's settings."""
    top = try_toplevel(vcs)
    if not top:
        return ""
    repo = vcs.for_path(top)
    return "".join(repo.read_file(name) + "\n" for name in AGENT_FILES if repo.is_file(name))


def parse_models(value):
    models = {}
    for part in value.split():
        slot, sep, model = part.partition("=")
        if not sep or slot not in MODEL_SLOTS or not model:
            raise Error(f"`sdd-models: {value}`: give any of {' '.join(f'{s}=<model>' for s in MODEL_SLOTS)}")
        models[slot] = model
    return models


def models_config(vcs):
    """The models the repo's orchestrated runs use per slot (orchestrating.md, "Models"), from its `sdd-models:` line."""
    m = MODELS_RE.search(agent_files_text(vcs))
    return parse_models(m.group(1)) if m else {}


def parse_review_areas(value):
    areas = value.split()
    check_areas(areas)
    return areas


def review_areas_config(vcs):
    """The areas whose PRs the repo's orchestrated runs leave to the user (orchestrating.md, "Merge"), from its `sdd-review-areas:` line."""
    m = REVIEW_AREAS_RE.search(agent_files_text(vcs))
    return parse_review_areas(m.group(1)) if m else []


def parse_push_dropped(value):
    if value not in PUSH_DROPPED:
        raise Error(f"`sdd-push-dropped: {value}`: give one of {', '.join(PUSH_DROPPED)}")
    return value


def push_dropped_config(vcs):
    """What the repo's orchestrated runs push of a dropped task's work, from its `sdd-push-dropped:` line, or None."""
    m = PUSH_DROPPED_RE.search(agent_files_text(vcs))
    return parse_push_dropped(m.group(1)) if m else None


def host_config(vcs):
    """(host, merge method, auto) from the agent-file section of the checkout `vcs` is in, where setup records how
    the repo's PRs land. Without them: GitHub, squash, merged at once."""
    text = agent_files_text(vcs)
    name, merge = HOST_RE.search(text), MERGE_RE.search(text)
    name = name.group(1) if name else "github"
    if name not in HOSTS:
        raise Error(f"`sdd-host: {name}`: the workflow supports {', '.join(HOSTS)}")
    method, flags = (merge.group(1), merge.group(2).split()) if merge else ("squash", [])
    if method not in MERGE_METHODS or any(f != "auto" for f in flags):
        raise Error(f"`sdd-merge: {merge.group(0).split(':', 1)[1].strip()}`: give one of {', '.join(MERGE_METHODS)}, optionally followed by `auto`")
    return name, method, "auto" in flags


def config(vcs):
    """The settings of the checkout `vcs` is in: {host, merge_method, auto_merge, models, review_areas, push_dropped}."""
    host_name, method, auto = host_config(vcs)
    return {"host": host_name, "merge_method": method, "auto_merge": auto, "models": models_config(vcs), "review_areas": review_areas_config(vcs),
            "push_dropped": push_dropped_config(vcs)}


def tooling_url(vcs):
    """Where this CLI and the skills come from, so a repo's agent file can point readers there."""
    url = vcs.for_path(HERE).remote_url(REMOTE)
    if not url:
        return None
    m = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?$", url)
    if m:
        url = f"https://{m.group(1)}/{m.group(2)}"
    return url.removesuffix(".git")


def format_section(url, path, host_lines=()):
    hosting = "".join(f"{line}\n" for line in host_lines)
    origin = f"installed from {url} (`ai-workflow/install.sh`)" if url else "installed by the `ai-workflow` tooling (`install.sh`)"
    return (
        f"{SECTION_HEADER}\n"
        f"## Task workflow\n\n"
        f"This project tracks architecture decisions, business rules and tasks with the `sdd` CLI. The CLI and the agent skills it relies on "
        f"(`sdd-planning`, `sdd-claim-task`, `sdd-review-task`, `sdd-orchestrate`) are {origin}.\n\n"
        f"sdd: {path}\n{hosting}\n"
        f"When planning a feature, use the `sdd-planning` skill. When working on or claiming a task, use the `sdd-claim-task` skill. When reviewing a task's PR, use the `sdd-review-task` skill. When orchestrating tasks with sub-agents, use the `sdd-orchestrate` skill. "
        f"To write or revise the project's goal or principles docs, use the `sdd-setup-task-workflow` skill. "
        f"An idea to plan later rather than now is recorded with `sdd idea <slug> --title \"...\" --areas <area>... [--after <task>...]`, "
        f"filling in its Idea and Context sections so it stands alone; planning sessions pick it up from there. "
        f"Code whose shape follows from an ADR or a business rule cites it in a comment (`adr: <name>`, `rule: <name>`).\n\n"
        f"`{path}/goal.md` and `{path}/principles.md`, when present, say what the project is for and the rules every change must respect: read them before planning or reviewing, and treat them as the context every task belongs to. "
        f"`sdd checks --task <slug>` prints the project-specific review checks of the records and specs a task links.\n"
        f"{SECTION_FOOTER}\n"
    )


def hosting_lines(content, args=None):
    """The `sdd-host:`, `sdd-merge:`, `sdd-models:`, `sdd-review-areas:` and `sdd-push-dropped:` lines of the section: what
    `sdd init`'s flags say, else what it has now."""
    given = {k: getattr(args, k, None) for k in ("host", "merge_method", "auto_merge", "review_area", "push_dropped")}
    current = PUSH_DROPPED_RE.search(content)
    push_dropped = given["push_dropped"] or (parse_push_dropped(current.group(1)) if current else None)
    current = REVIEW_AREAS_RE.search(content)
    review_areas = parse_review_areas(current.group(1)) if current else []
    if given["review_area"]:
        review_areas = [] if given["review_area"] == ["none"] else given["review_area"]
    current = MODELS_RE.search(content)
    models = parse_models(current.group(1)) if current else {}
    for slot in MODEL_SLOTS:
        model = getattr(args, f"model_{slot}", None)
        if model == "none":
            models.pop(slot, None)
        elif model:
            models[slot] = model
    name, merge = HOST_RE.search(content), MERGE_RE.search(content)
    name = given["host"] or (name.group(1) if name else None)
    method, flags = (merge.group(1), merge.group(2).split()) if merge else (None, [])
    method = given["merge_method"] or method
    auto = given["auto_merge"] == "yes" if given["auto_merge"] else "auto" in flags
    lines = [f"sdd-host: {name}"] if name else []
    if method or auto:
        lines.append(f"sdd-merge: {method or 'squash'}{' auto' if auto else ''}")
    if models:
        lines.append("sdd-models: " + " ".join(f"{s}={models[s]}" for s in MODEL_SLOTS if s in models))
    if review_areas:
        lines.append("sdd-review-areas: " + " ".join(review_areas))
    if push_dropped:
        lines.append(f"sdd-push-dropped: {push_dropped}")
    return lines
