"""Runs ready tasks of the task workflow end to end with headless agents, without a model in the loop.

The loop of `orchestrating.md` is rules over state that git and the hosting service already hold
(task files, PR comment markers, `sdd round`), so a script runs it, and models run only for the
work (worker, reviewer, fix worker) and for the steps that need judgement (a disputed finding, a
failure the script can't classify). Each agent is a fresh headless session that reads its role
file, so no context grows across the run.

State: whatever git and the host hold is derived again on every refresh; `run.json`, in the run's
directory under the git common dir, keeps only what nothing else does (the settings, the agents
running, what a handback said that the next dispatch or the report needs). Killing the driver and
starting it again loses nothing: agents whose process is gone are read from their logs, or count
as a failed attempt. Several runs can share a repo: they coordinate only through what is pushed.

The driver calls `sdd.ops` in process, over one snapshot of the data per refresh, and reaches git, the hosting service
and its own state only through the `Vcs`, `Host` and `Store` ports, which a test hands it in-memory stand-ins for
(adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin, adr: 2026-12-17-ports-and-dst-for-sdd-testing).
"""
import contextlib
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import uuid

from . import errors, ops
from .errors import Error
from .ops.common import latest_main
from .ops.queries import format_escalations, questions_added_since
from .ops.settings import PUSH_DROPPED, host_config
from .ports import HOSTS, GitVcs, VcsError
from .project import REMOTE, Project, RevProject

HERE = os.path.dirname(os.path.realpath(__file__))
REWORK_REFS = "refs/sdd/rework/"
FINDINGS_REF = "findings/"  # <slug>/findings/<comment>, beside <slug>/<round>
# Not under refs/sdd/resume/: a ref there per task can't be pushed while an older driver's refs/sdd/resume/<slug>/<question> exists.
OWNER_REFS = "refs/sdd/owner/"
ATTEMPT_REFS = "refs/sdd/attempts/"  # <slug>/<n>: an earlier attempt's head, kept before a retake resumes from it
WIP_SUBJECT = "WIP: uncommitted work of the dropped attempt"
REFRESH_SECONDS = 120
POLL_SECONDS = 5
STALL_SECONDS = 30 * 60
BUSY_STALL_SECONDS = 2 * 60 * 60  # the same while a command the agent started runs: a check suite can queue behind others and print nothing for long
BLOCKED_ALERT_SECONDS = 30 * 60  # a blocked run alerts again after this long with nothing moving
# Headless `claude -p` stops background subagents 10m after the parent's last turn without waking the parent;
# 40m covers long migration/test subagents (observed up to ~26m) while keeping a backstop cap.
BG_WAIT_CEILING_MS = 40 * 60 * 1000
ATTEMPTS = 2  # a step whose agent fails is tried once more, then the task is dropped
MERGE_RETURN_CAP = 2  # merges the host turned back (a conflict, a failed check) before the PR goes to the user
REPLAN_LIMIT = 3
CONTROL_ON_REFRESH = ("targets", "continue", "add")  # what the commands ask that `Driver.apply_control` applies on a refresh
FETCH_RETRY_SECONDS = (10, 30, 90)  # a network or GitHub blip passes within these; past them it's an outage
UNREACHABLE_REDOS = 5  # an agent's step that stopped on the network runs again this often, after a fetch gets through, before it counts as failed
RISKS = ("low", "medium", "high", "critical")
MERGE_POLICIES = ("none", "low", "medium", "high", "all")
# The key a role's report must start with to be usable (role files, "Handback").
FIRST_KEY = {"worker": ("pr", "stopped", "taken", "unreachable"), "review": ("review", "stopped", "unreachable"),
             "fix": ("checks", "stopped", "unreachable"), "final-fix": ("checks", "stopped", "unreachable"),
             "judge": ("decision",), "triage": ("retry", "drop", "user")}
NETWORK_RE = errors.NETWORK_RE  # what git and gh print when the network failed, not the request
PUSHING_ROLES = ("worker", "fix", "final-fix")
USAGE_LIMIT_RETRY_SECONDS = 60 * 60  # the account's usage limit is tried again this often: the user may raise it, and a reset may be late
UNREACHABLE_PING_SECONDS = 60 * 60  # a flaky network pings once an hour, not on every outage
USER_PR_CHECK_SECONDS = 10 * 60  # a PR left to the user is asked of the host this often whether they closed it
PROMPT_FINDINGS = "Also apply these, which came in the prompt (role-fix.md, \"A finding that comes in the prompt\"), and add source=prompt to the decisions marker:"
ROLE_FILE = {"worker": "role-worker.md", "review": "role-review.md", "rereview": "role-rereview.md", "fix": "role-fix.md", "final-fix": "role-fix.md"}
DEFAULT_MODELS = {"light": "sonnet", "default": None, "stronger": "fable"}


class Failure(Error):
    """A command or `sdd` operation the run depends on failed: what triage gets. `cmd` is the command, as the command
    line runs it (`sdd ready --for x`, `sdd host pr-state 1`)."""

    def __init__(self, cmd, output):
        super().__init__(f"`{' '.join(cmd)}` failed:\n{output.strip()}")
        self.cmd, self.output = cmd, output


class Unreachable(Failure, errors.Unreachable):
    """The remote or the host is out of reach (a fetch failed through every retry, a command failed on the network):
    no task's step is to blame, and the step runs again once a fetch gets through."""


# A step that failed: an operation, a host verb (`Driver.call`) or git (`VcsError`). `errors.Unreachable` is caught ahead
# of these wherever the remote being out of reach is told apart.
FAILED = (Failure, VcsError)


def failure_of(e):
    """(command, output) of what failed in a step, for triage: a `Failure`, git's error, or an `sdd` error raised in process."""
    if isinstance(e, Failure):
        return e.cmd, e.output
    if isinstance(e, VcsError):
        return e.cmd, e.detail or str(e)
    return ["sdd"], str(e)


def output_of(e):
    return e.output if isinstance(e, Failure) else e.detail if isinstance(e, VcsError) and e.detail else str(e)


def last_line(e):
    """The last line of what a failure said."""
    return (output_of(e).strip().splitlines() or ["no output"])[-1]


def quietly(fn, *args, default=None, failing=VcsError, **kwargs):
    """`fn(*args, **kwargs)`, or `default` when it fails with `failing`: a git command whose failure only means "no", or
    "not now"."""
    try:
        return fn(*args, **kwargs)
    except failing:
        return default


def plain(result):
    """An `sdd.ops` result as the command line's `--json` prints it: plain lists, dicts and strings, to keep in `run.json`
    or `status.json` and compare as the driver always has."""
    return json.loads(json.dumps(result.json() if hasattr(result, "json") else result))


def main_files(proj):
    """The tasks and questions as the remote main has it, fetched if within reach; local-mode data has no main: as it is."""
    return proj if proj.mode == "local" else RevProject(proj, latest_main(proj.repo), dirs=("tasks", "questions"))


def docs_dir():
    # lib/sdd of the feature, or of the rendered install: the docs are next to lib/.
    root = os.path.normpath(os.path.join(HERE, "..", ".."))
    installed = os.path.join(root, "docs", "sdd")
    return installed if os.path.isdir(installed) else os.path.join(root, "docs")


def parse_report(text):
    """The `key=value` lines of a handback, in order; anything else in the message is ignored, and so is a key
    whose value is empty or `none`: agents fill in keys that don't apply."""
    pairs = ((m.group(1), m.group(2).strip()) for m in re.finditer(r"^([a-z_]+)=(.*)$", text or "", re.M))
    return [(k, v) for k, v in pairs if v and v.lower() != "none"]


def values(report, key):
    return [v for k, v in report if k == key]


def first(report, key):
    found = values(report, key)
    return found[0] if found else None


def pr_number(url):
    """The PR number of a report's `pr=`, or None. Workers add to the URL at times ("…/pull/12 (head abc123)"): the
    number ends its first word."""
    words = (url or "").split()
    number = re.search(r"(\d+)/?$", words[0]) if words else None
    return int(number.group(1)) if number else None


def did_its_step(role, report):
    return bool({k for k, _ in report} & (set(FIRST_KEY[role]) - {"stopped", "unreachable"}))


def risk_allowed(policy, risk):
    if policy == "all":
        return True
    if policy == "none" or risk not in RISKS:
        return False
    return RISKS.index(risk) <= RISKS.index(policy)


def user_reviews(areas, review_areas):
    """The first (area, review area) where the area is the review area or under it: `web/ui` covers `web/ui/forms`,
    not `web` or `web/uikit`."""
    for area in areas:
        for wanted in review_areas:
            if area == wanted or area.startswith(wanted + "/"):
                return area, wanted
    return None


class ClaudeRunner:
    """Starts each agent as a headless `claude -p` with a session ID chosen up front, so a later
    message can resume it and a restarted driver can find its log. `run`: the run's name, which each agent
    gets as `SDD_RUN=<host>:<run>` so the claims it makes name the run."""

    def __init__(self, command="claude", run=None):
        self.command = shlex.split(command)
        self.procs = {}
        env = {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": str(BG_WAIT_CEILING_MS), **os.environ}
        if run:
            env["SDD_RUN"] = run_id(run)
        self.env = env

    def start(self, prompt, cwd, log, model=None, session=None, resume=None):
        cmd = [*self.command, "-p", prompt, "--output-format", "stream-json", "--verbose"]
        cmd += ["--resume", resume] if resume else ["--session-id", session]
        if model:
            cmd += ["--model", model]
        out = open(log, "a")
        p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env=self.env)
        out.close()
        self.procs[p.pid] = p
        return p.pid

    def find(self, session):
        """The pid of the running agent of `session`, or None: all a driver that died before saving the pid left of it."""
        try:
            out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,pgid=,args="], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 errors="replace").stdout
        except OSError:  # no `ps` here
            return None
        flags = (f"--session-id {session}", f"--resume {session}")
        for line in out.splitlines():
            fields = line.split(None, 2)
            # The group's leader only: what `start` started, whose pid `stop` signals the group of.
            if len(fields) == 3 and fields[0] == fields[1] and any(flag in fields[2] for flag in flags):
                return int(fields[0])
        return None

    def alive(self, pid):
        if pid is None:
            return False
        if pid in self.procs:
            return self.procs[pid].poll() is None
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def busy(self, pid):
        """Whether a command the agent started still runs. Only its descendants outside its own process group count: the
        CLI gives each command a group of its own, and keeps in the agent's the MCP servers, which run as long as it does."""
        try:
            out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="], stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
        except OSError:  # no `ps` here
            return False
        children = {}
        for child, parent, group, stat in (line.split()[:4] for line in out.splitlines()):
            children.setdefault(int(parent), []).append((int(child), int(group), stat))
        todo = [pid]
        while todo:
            for child, group, stat in children.get(todo.pop(), []):
                if group != pid and not stat.startswith("Z"):
                    return True
                todo.append(child)
        return False

    def stop(self, pid):
        if pid is None:
            return
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGTERM)

    @staticmethod
    def result(log):
        """The final message of a stream-json log, or None when the session ended without one."""
        with contextlib.suppress(FileNotFoundError), open(log) as f:
            return final_result(f.read())
        return None

    @staticmethod
    def usage_limit(log):
        """The account's usage limit a stream-json log ended on: {message, resets_at (epoch seconds, or None)}; None when the
        session ended any other way."""
        with contextlib.suppress(FileNotFoundError), open(log) as f:
            return usage_limit(f.read())
        return None


def events(stream):
    """The events of a stream-json log's text."""
    # Not `splitlines`: it also splits on U+2028 and others that JSON leaves unescaped inside a string.
    for line in (stream or "").split("\n"):
        with contextlib.suppress(ValueError):
            event = json.loads(line)
            if isinstance(event, dict):
                yield event


def on_usage_limit(event):
    """Whether a `result` event is of a session the usage limit ended. Its `subtype` is `success` all the same."""
    return bool(event.get("is_error")) and event.get("api_error") == "usage_limit_reached"


def final_result(stream):
    """As `ClaudeRunner.result`, of the log's text. One that ended on the usage limit has the limit's message there: the
    agent's is then its last one with a report, if it gave one before a background task woke it into the limit."""
    text, reported, limited = None, None, False
    for event in events(stream):
        said = []
        if event.get("type") == "result":
            text, limited = event.get("result"), on_usage_limit(event)
            said = [text]
        elif event.get("type") == "assistant" and not event.get("parent_tool_use_id"):
            content = (event.get("message") or {}).get("content")
            said = [block.get("text") for block in content or [] if isinstance(block, dict) and block.get("type") == "text"]
        reported = next((m for m in said if parse_report(m)), reported)
    return reported if limited else text


def usage_limit(stream):
    """As `ClaudeRunner.usage_limit`, of the log's text."""
    final, resets_at = {}, None
    for event in events(stream):
        if event.get("type") == "result":
            final = event
        elif event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            if info.get("status") == "rejected":
                at = info.get("resetsAt")
                resets_at = at if isinstance(at, (int, float)) else None
    return {"message": final.get("result") or "usage limit reached", "resets_at": resets_at} if on_usage_limit(final) else None


class Notifier:
    """Desktop notifications and, with `SDD_NOTIFY_URL` set (an ntfy topic, say), a POST to it."""

    def __init__(self, run_name=None):
        self.title = f"sdd orchestrate {run_name}" if run_name else "sdd orchestrate"

    def ping(self, text):
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", self.title, text], stdin=subprocess.DEVNULL, capture_output=True)
        url = os.environ.get("SDD_NOTIFY_URL")
        if url:
            with contextlib.suppress(OSError):
                urllib.request.urlopen(urllib.request.Request(url, data=text.encode(), method="POST"), timeout=10)


class Driver:
    """`repo`: the user's checkout. `vcs` (git there), `host` (the repo's hosting service) and `store` (the run's state)
    are the ports the driver reaches the world through, with `runner` for agents, `notifier`, `clock` and `sleep`; a
    test hands it stand-ins for each (adr: 2026-12-17-ports-and-dst-for-sdd-testing)."""

    def __init__(self, repo, store, runner=None, notifier=None, clock=time.time, sleep=time.sleep, vcs=None, host=None):
        self.repo = repo
        self.store = store
        self.vcs = vcs or GitVcs(repo)
        self.vcs_at = {}
        self.branch = None  # the remote's default branch, once known
        self.given_host = host  # else the one the repo's `sdd-host:` line names, made on first use
        self._host = host
        self.runner = runner or ClaudeRunner()
        self.notifier = notifier or Notifier()
        self.clock = clock
        self.sleep = sleep
        self.run = store.read("run.json")
        self.docs = docs_dir()
        self.name = store.name
        parent, name = os.path.split(repo.rstrip(os.sep))
        self.wt_root = os.path.join(parent, f"{name}-worktrees")
        # Task worktrees are per task, which is in one run only; the orchestrator's is per run.
        self.orch = os.path.join(self.wt_root, f"orchestrator-{self.name}")
        self.last_refresh = None
        self.proj = None  # the data in the orchestrator's worktree, opened once that worktree exists
        self.rel = None  # `data_rel`, once known
        self.snap = None  # main as the last refresh read it, which every query until the next one reads
        self.raised = (None, [])  # (snapshot, `raised_questions` of it)
        self.list = {}
        self.questions = {}
        self.closures = {}
        self.holders = {}  # who holds a task's lock, as `take_owner` last found it
        self.slot_waits = set()  # PRs the last `adopt` would have taken on but for a free slot
        self.skips_said = {}  # why a task was last skipped, so a skip found again on each refresh is told once

    # --- the ports ---------------------------------------------------------------------------

    def at(self, path):
        """Git and the files, seen from `path`: the orchestrator's worktree, a task's."""
        if path not in self.vcs_at:
            self.vcs_at[path] = self.vcs.for_path(path)  # kept: each asks git for its top level once
        return self.vcs_at[path]

    @property
    def host(self):
        """The repo's hosting service (hosting.md), for the PRs of the orchestrator's worktree."""
        if self._host is None:
            self._host = self.host_at(self.orch if self.vcs.is_dir(self.orch) else self.repo)
        return self._host

    def host_at(self, path):
        """The hosting service the `sdd-host:` line of main, as the run's worktree has it, names, for the PRs of the
        checkout at `path`: the data's repo, which may not be the code's."""
        if self.given_host is not None:
            return self.given_host
        name, method, auto = self.call(["sdd", "config"], host_config, self.at(self.orch if self.vcs.is_dir(self.orch) else self.repo))
        return HOSTS[name](path, method, auto)

    def call(self, cmd, fn, *args, **kwargs):
        """`fn(*args, **kwargs)`, an `sdd` operation or a host verb run in process. Its failure is a `Failure` naming `cmd`,
        the command line that does the same, which is what triage reads; `Unreachable` when the remote or the host stayed
        out of reach."""
        try:
            return fn(*args, **kwargs)
        except Failure:
            raise
        except errors.Unreachable as e:
            raise Unreachable(cmd, str(e)) from None
        except Error as e:
            raise Failure(cmd, str(e)) from None

    def hosted(self, verb, *args):
        """One operation on the hosting service, as `sdd host <verb>` does it."""
        args = [str(a) for a in args]  # as the command line gives them
        return self.call(["sdd", "host", verb, *args], getattr(self.host, verb.replace("-", "_")), *args)

    def pr_find(self, slug, *which):
        """The numbers of the task branch's PRs, as text: the open ones, or those `which` asks for (hosting.md)."""
        return [str(n) for n in self.hosted("pr-find", slug, *which)]

    def branch_pr(self, slug):
        """The PR an earlier attempt left on the task's branch, for one no run record here names: the open one, else the
        last closed without merging. None when there is none or the host refuses to list them; one out of reach raises, so
        the pick is tried again."""
        try:
            prs = self.pr_find(slug) or self.pr_find(slug, "unmerged")
        except errors.Unreachable:
            raise
        except Error:
            return None
        return max(map(int, prs), default=None)

    def project(self):
        if self.proj is None:
            self.proj = self.call(["sdd", "root"], Project.open, self.at(self.orch))
        return self.proj

    def data(self):
        """The snapshot every query reads: main as the last refresh read it."""
        if self.snap is None:
            self.snap = self.call(["sdd", "list"], self.project().snapshot)
        return self.snap

    def main_files(self):
        return self.call(["sdd", "--main", "list"], main_files, self.project())

    # --- setup -------------------------------------------------------------------------------

    def start(self, settings, added=(), stored=False, left=None, outside_ok=False, let_go=None, earlier=None, given=(), force=False,
              choice=None, command=None):
        """A new run: the orchestrator's worktree at origin/main, the start commit, and the task set. `added`: tasks
        a run over every task had added, taken in as `add` does. `stored`: the scope is an ended run's, whose
        tasks may have left main since. `left`: the tasks the ended run of this name left unfinished, by slug, with
        its record of each (`left_unfinished`). `outside_ok`: the user allowed tasks waiting on prerequisites
        outside the run (`refuse_outside_prereqs`). `let_go`: its records of those it dropped or left to the user (`let_go`).
        `earlier`: the tasks that ended run let go (`earlier_starts`). `given`: the tasks and targets on the command line,
        which `force` and `choice` are about (`taking_back`, whose `command` this is). Returns what it prints."""
        created = not self.vcs.is_dir(self.orch)
        self.ensure_orchestrator_worktree()
        main = self.at(self.orch).rev_parse(f"{REMOTE}/{self.default_branch()}")
        self.run = {"started": {"at": self.clock(), "main": main}, "settings": settings, "main_seen": main, "pid": os.getpid(),
                    "tasks": {}, "targets": {}, "allowed": None, "notices": [], "finished": None, "picked": 0, "let_go": let_go or {}}
        self.load_data()
        unknown = [s for s in settings["targets"] + settings["slugs"] + list(added) if s not in self.list]
        try:
            if unknown and not stored:
                raise Error(f"not tasks on main: {', '.join(unknown)}")
            if unknown:
                print(f"run {self.name} drops what is no longer a task on main: {', '.join(unknown)}", file=sys.stderr)
                named = settings["targets"] or settings["slugs"]
                settings["targets"], settings["slugs"] = [s for s in settings["targets"] if s in self.list], [s for s in settings["slugs"] if s in self.list]
                added = [s for s in added if s in self.list]
                if named and not (settings["targets"] or settings["slugs"]):
                    raise Error(f"none of run {self.name}'s tasks is on main any more: name the tasks or targets to start it with")
            if settings["targets"]:
                for target in settings["targets"]:
                    self.run["targets"][target] = {"baseline": sorted(self.plan(target)), "seen": None, "paused": False, "reached": False}
            elif settings["slugs"]:
                self.run["allowed"] = list(settings["slugs"])
            else:
                every = [s for s, t in self.list.items() if t["state"] in ("todo", "tech-debt", "bug")]
                self.run["allowed"] = list(dict.fromkeys(every + list(added)))
                if added:
                    self.run["added"] = list(added)  # as `add` keeps them: their `needs` don't skip them
            left = {s: t for s, t in (left or {}).items() if self.list.get(s, {}).get("state") == "in-progress"
                    and (not t.get("left_to_user") or self.still_mine(s))
                    and not self.had_by_others(s, t)}
            if left:
                # Started again by its name, the run goes on with the PRs it left: `adopt` takes each on, now or once
                # nothing holds it, as `add` keeps a task in progress (adr: 2026-11-25-runs-share-a-repo-through-git).
                self.run["left"], self.run["take_on"] = left, list(left)
                if self.run["allowed"] is not None:  # so one released meanwhile is the run's to start
                    self.run["from_left"] = [s for s in left if s not in self.run["allowed"]]
                    self.run["allowed"] += self.run["from_left"]
            # What the earlier start let go stays on record, so what it did with a task outlives the state this start replaces.
            self.run["earlier"] = {s: t for s, t in (earlier or {}).items() if s not in left and self.list.get(s, {}).get("state") == "in-progress"}
            forced, lines = self.taking_back([s for s in dict.fromkeys(given) if s in self.list], force, choice or {}, command)
            self.run["forced"] = forced
            self.run["chosen"] = {s: choice for s in given if s not in forced} if choice else {}
            if not outside_ok:
                self.refuse_outside_prereqs(settings["targets"] or settings["slugs"], "start")
        except Error:
            if created:  # a start that fails leaves nothing behind: the run it would have replaced stays as it was
                self.vcs.worktree_remove(self.orch)
            raise
        self.store.write("control.json", {})  # the ended run's `stop` would keep this one from taking a PR on
        for slug, t in self.run["earlier"].items():
            if ((t.get("final") or {}).get("state") == "dropped" and slug not in given
                    and quietly(self.pr_find, slug, failing=Error) == []):
                self.notice(f"{slug}: dropped by this run and still claimed, so left out: `sdd orchestrate add {slug} --run {self.name}` "
                            "shows what forcing it would do", slug=slug)
        self.adopt()
        self.save()
        return lines

    # --- taking back what a run dropped --------------------------------------------------------

    def dropped_record(self, slug):
        """(run name, its record) when the newest record a run of this machine has of the task says it dropped it."""
        found = newest_record(self.every_run(), slug)
        return (found[0], found[2]) if found and (found[2].get("final") or {}).get("state") == "dropped" else None

    def every_run(self):
        """`runs`, with this run as it is now rather than as it last saved."""
        return [(n, s) for n, s in self.runs() if n != self.name] + ([(self.name, self.run)] if self.run else [])

    def claim_now(self, slug):
        """The `claimed:` stamp the remote's main has for the task, or None when it isn't in progress there."""
        tasks = plain(ops.list_tasks(self.main_files()))
        return next((t["claimed"] for t in tasks if t["slug"] == slug and t["state"] == "in-progress"), None)

    def claim_at_drop(self, slug, record):
        """The claim stamp main had when the run dropped the task, or None when it can't be told (not claimed yet, or a record
        of a run whose data isn't in the repo from before it kept the stamp)."""
        snap = record.get("dropped_on") or {}
        rel = self.data_rel()
        if rel is None or not snap.get("main"):
            return snap.get("claim")
        path = os.path.join(rel, "tasks/in-progress", f"{slug}.md")
        return claimed_field(quietly(self.at(self.orch).read_file, path, rev=snap["main"], default="", failing=FileNotFoundError))

    def force_refusal(self, slug, name, record, claimed):
        """Why `--force` doesn't take back a task run `name` dropped, `claimed` being its claim on main; None when it does."""
        busy = self.run_elsewhere(slug)
        if busy:
            return f"is {busy}"
        lock = self.lock_holder(self.owner_ref(slug))[0]
        if lock and lock != self.me and not self.lock_left(lock, slug):
            return f"is locked by {describe_holder(lock)}"
        by = claim_run(claimed)
        if not by:
            return "is claimed outside a run"
        host_name, _, run_name = by.rpartition(":")
        if host_name != socket.gethostname():
            return f"is claimed by {describe_holder(by)}, which this machine can't check"
        if run_name not in dict(self.every_run()):
            return f"is claimed by run {run_name}, which has {NO_STATE}"
        if self.claimed_since(slug, name, record, claimed):
            return f"was claimed again since the drop, by run {run_name}"
        return None

    def taking_back(self, slugs, force, choice, command):
        """What an `add` or a `start` naming `slugs` does about those a run here dropped that main still has claimed, with no
        open PR. With `force`, ({slug: what the driver checks is unchanged}, the lines saying what is taken); without, it
        raises with those lines and the `command` that forces it. It raises too for a task `--force` can't take. Taking a
        claim and a drop over is the user's call (rule: 2026-10-31-the-user-owns-the-decisions)."""
        forced, lines, refused = {}, [], []
        for slug in slugs:
            info = self.list.get(slug)
            if not info:
                continue
            if choice:
                why = self.choice_refusal(slug, choice)
                if why:
                    refused.append(f"{slug}: {why}")
                    continue
            if info["state"] != "in-progress":
                continue
            dropped = self.dropped_record(slug)
            if not dropped:
                record = newest_record(self.every_run(), slug)
                # Another's: a run going here works on it, or no run here has heard of it.
                others = record[3] and record[0] != self.name if record else True
                if force and others and self.pr_find(slug) == []:
                    refused.append(f"{slug} {self.held_outside(slug, info)['text']}")
                elif choice:
                    refused.append(f"{slug}: --fresh and --from apply to a task not started, or one a run dropped that has no open PR")
                continue
            if self.pr_find(slug):
                continue
            name, record = dropped
            claimed = self.claim_now(slug)
            if claimed is None:
                continue  # released meanwhile: nothing to override
            why = self.force_refusal(slug, name, record, claimed)
            point = None
            if not why:
                point, why = self.resume_point(slug, act=False, choice=choice)
                why = why and f"waits for you: {why}"
            if why:
                refused.append(f"{slug}: it can't be taken back, as it {why}" if not why.startswith("waits") else f"{slug} {why}")
                continue
            forced[slug] = {"claim": claimed, "choice": choice, **self.point_key(slug, point)}
            lines += self.force_lines(slug, name, record, claimed, point, choice)
        if refused:
            raise Error("\n".join(refused))
        if forced and not force:
            alternative = " or ".join(f"`sdd release {s}`" for s in forced)
            raise Error("it takes --force to take back what a run dropped and main still has claimed; nothing was done.\n" + "\n".join(lines) +
                        f"\nwith --force: `{command} --force`; a session shows the user the above and asks before it runs that.\n"
                        f"or re-plan first: {alternative}")
        return forced, lines

    def choice_refusal(self, slug, choice):
        """Why `--fresh` or `--from` can't apply to the task, whatever its state on main; None when it can."""
        t = ((self.run or {}).get("tasks") or {}).get(slug)
        if t and not t["final"]:
            return "this run is working on it, so --fresh and --from don't apply"
        if self.pr_find(slug):
            return "it has an open PR, which --fresh and --from don't apply to"
        if choice.get("from"):
            local = self.vcs.rev_parse(f"refs/heads/{slug}", check=False)
            return self.chosen_point(slug, choice, local, self.remote_head(slug), False, self.uncommitted(slug))[1]
        return None

    def uncommitted(self, slug):
        """What the task's worktree has uncommitted, as git status lists it, when it is on the task's branch; else ""."""
        wt = self.worktree(slug)
        on_branch = any(os.path.realpath(path) == os.path.realpath(wt) and ref == f"refs/heads/{slug}" for path, ref in self.worktrees())
        return self.at(wt).status_porcelain().strip() if on_branch and self.vcs.is_dir(wt) else ""

    def point_key(self, slug, point):
        point = point or {}
        return {"head": point.get("head"), "aside": point.get("aside", []), "uncommitted": self.uncommitted(slug)}

    def force_lines(self, slug, name, record, claimed, point, choice):
        """What forcing `slug` takes over and overrides, for the user to decide on."""
        main = f"{REMOTE}/{self.default_branch()}"
        head = (point or {}).get("head")
        if choice.get("fresh"):
            takes = f"starts from {main} (--fresh)"
        elif not head:
            takes = f"nothing was kept: it starts from {main}"
        else:
            commits = self.ahead_of_main(head)
            wip = sum(1 for _, subject in commits if subject.startswith(WIP_SUBJECT))
            remote = self.remote_head(slug)
            where = ("pushed" if remote and self.is_ancestor(head, remote) else
                     f"pushed up to {remote[:12]}" if remote and self.is_ancestor(remote, head) else "local only")
            source = f" (--from {choice['from']})" if choice else ""
            takes = (f"resumes branch {slug} at {head[:12]}{source}: {len(commits)} commit{'' if len(commits) == 1 else 's'} {main} lacks"
                     f"{f', {wip} WIP' if wip else ''}; {where}")
            wt = self.worktree(slug)
            if (point or {}).get("reuse") and self.at(wt).status_porcelain().strip():
                takes += f"; the uncommitted changes in {wt} are committed as WIP first"
        aside = (point or {}).get("aside", [])
        if aside:
            takes += f"; {', '.join(h[:12] for h in aside)} is archived under {ATTEMPT_REFS}{slug}/ and left behind"
            if point["drop_remote"]:
                takes += f", and the branch {slug} is deleted on {REMOTE}"
        final = record["final"]
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(final["at"]))
        return [f"{slug}:", f"  takes over: {takes}",
                f"  overrides: the drop by run {name or '(unnamed)'} on {when} ({final['reason']}), and the claim on main ({claimed})"]

    def queue_forced(self, slug):
        """Whether the forced take of `slug` can start once a slot is free."""
        return (slug not in self.run.get("skipped", {}) and not self.unmet(slug)
                and (not self.over_budget() or slug in self.run["tasks"]))

    def unmet(self, slug):
        return [p for p in self.list.get(slug, {}).get("after", []) if self.list.get(p, {}).get("state") != "done"]

    def force_changed(self, slug, request):
        """What differs from what the user's `--force` command printed, or why the task can't be taken back any more."""
        claimed = self.claim_now(slug)
        if claimed != request["claim"]:
            return f"its claim changed: {claimed or 'main no longer has it in progress'}, where it was {request['claim']}"
        dropped = self.dropped_record(slug)
        if not dropped:
            return f"it {f'is {self.run_elsewhere(slug)}' if self.run_elsewhere(slug) else 'is no longer a dropped task'}"
        why = self.force_refusal(slug, *dropped, claimed)
        if why:
            return f"it {why}"
        prs = self.pr_find(slug)
        if prs:
            return f"it has an open PR now (#{', #'.join(prs)})"
        point, why = self.resume_point(slug, act=False, choice=request["choice"])
        if why:
            return why
        key = self.point_key(slug, point)
        if key["uncommitted"] != request.get("uncommitted", key["uncommitted"]):
            return f"the uncommitted work in {self.worktree(slug)} changed"
        # Fewer heads aside: a take the host cut short had archived them already.
        if key["head"] != request["head"] or not set(key["aside"]) <= set(request["aside"]):
            heads = ", ".join(h[:12] for h in [key["head"], *key["aside"]] if h) or "none"
            return f"the head to resume changed (now {heads})"
        return None

    def take_forced(self, slug):
        """One forced take (`taking_back`), once a slot is free: refused if what the user confirmed changed, else the task's
        lock, then the pick."""
        request = self.run["forced"][slug]
        try:
            changed = self.force_changed(slug, request)
        except errors.Unreachable:
            raise
        except Error:
            return  # the remote or the host couldn't tell: the next pass tries again
        taken = None if changed else self.take_owner(slug, "forced by the user")
        if taken is False:
            changed = f"it is locked by {describe_holder(self.holders[slug])}"
        if changed:
            del self.run["forced"][slug]
            self.notice(f"{slug}: not forced, {changed}; `sdd orchestrate add {slug} --run {self.name}` shows what forcing it would do now",
                        slug=slug, blocking=True)
        elif taken:
            self.take(slug, request)
            t = self.run["tasks"].get(slug)
            if not t or t["final"]:
                self.push(f":{self.owner_ref(slug)}")

    def resume(self):
        self.run["pid"] = os.getpid()
        picking = self.run.pop("picking", None)  # a pick the driver died in, before the task had a record: the pass picks again
        try:
            self.ensure_orchestrator_worktree()
        except errors.Unreachable as e:
            if not self.vcs.is_dir(self.orch):
                raise
            self.unreachable(e)
        # `tick` reaps even when its refresh fails: agents are judged against main as last fetched, never against nothing,
        # nor against what a driver that died shipping a question left in the worktree.
        self.restore_orchestrator_worktree(f"{REMOTE}/{self.default_branch()}")
        self.load_data()
        # Another run's fresh worker leaves its worktree just as unused, and may outlive that run's driver.
        if picking and not self.run_elsewhere(picking) and not any(self.agent_running(state, picking) for _, state in self.runs()):
            self.remove_unused_worktree(picking)
        self.recover_agents()
        self.save()

    def recover_agents(self):
        """Settles each agent on record with no pid, whose driver died around its start (`dispatch`): found running, or
        ended with a log for `reap` to read; else it never started, and its step starts as if never tried."""
        for _, t in self.tasks():
            agent = t["agent"]
            if not agent or agent["pid"] is not None:
                continue
            agent["pid"] = self.runner.find(agent["session"])
            if agent["pid"] is None and not self.store.agent_log_size(agent["log"]):
                t["agents"].pop()
                t["agent"] = None
                if agent.get("step") not in (None, "reap"):  # a failed `reap` has no agent left to fail again on
                    del t["attempts"][f"triage:{agent['step']}"]  # no triage ran: the step, failing again, gets one
                else:
                    self.keep_step(t, agent)

    def agent_running(self, state, slug):
        """Whether the agent `state`, a run's, has on record for the task still runs, its driver gone or not."""
        agent = ((state.get("tasks") or {}).get(slug) or {}).get("agent")
        if not agent:
            return False
        return alive(agent["pid"] if agent["pid"] is not None else self.runner.find(agent["session"]))

    def remove_unused_worktree(self, slug):
        """A pick the driver died in may have made the task's worktree: still detached on main with nothing in it, it
        would read as an earlier attempt's in the way, and the task would wait for the user."""
        wt = self.worktree(slug)
        if not self.vcs.is_dir(wt):
            return
        at = self.at(wt)
        with contextlib.suppress(VcsError):
            if (at.symbolic_ref("HEAD") is None and not at.status_porcelain().strip()
                    and not at.log("HEAD", exclude=(f"{REMOTE}/{self.default_branch()}",), limit=1)):
                self.vcs.worktree_remove(wt, force=False)

    def ensure_orchestrator_worktree(self):
        self.fetch(self.repo)
        if not self.vcs.is_dir(self.orch):
            self.vcs.make_dir(self.wt_root)
            self.vcs.worktree_add(self.orch, f"{REMOTE}/{self.default_branch()}")
        self.at(self.orch).reset_hard(f"{REMOTE}/{self.default_branch()}")

    def restore_orchestrator_worktree(self, main):
        orch, rel = self.at(self.orch), self.data_rel()
        orch.reset_hard(main)
        if rel is not None:
            # A question copied here for a hold (`ship_question`) by a driver that died shipping it: untracked, it would read
            # as open for good, and go out with the next hold.
            orch.clean(os.path.join(rel, "questions"))

    def fetch(self, cwd):
        for delay in (*FETCH_RETRY_SECONDS, None):
            try:
                self.at(cwd).fetch(REMOTE, retry=False)
            except VcsError as e:
                if delay is None:
                    raise Unreachable(e.cmd, e.detail) from None
                self.sleep(delay)
                continue
            self.reachable()
            return

    def unreachable(self, e):
        """While the remote is out of reach the run starts nothing, since every agent needs it; the
        next refresh tries again. Only the first failure pings. `e`: an `Unreachable`, the driver's or one `sdd` raised."""
        if self.run.get("unreachable"):
            return
        self.run["unreachable"] = self.clock()
        text = (f"{REMOTE} is out of reach ({(output_of(e).strip().splitlines() or ['no output'])[0]}): the run starts nothing "
                f"until a refresh can fetch again")
        print(f"sdd orchestrate: {text}", file=sys.stderr)
        pinged = self.run.get("unreachable_pinged")
        ping = pinged is None or self.clock() - pinged >= UNREACHABLE_PING_SECONDS
        if ping:
            self.run["unreachable_pinged"] = self.clock()
        self.notice(text, blocking=ping)

    def reachable(self):
        since = (self.run or {}).get("unreachable")
        if since:
            self.run["unreachable"] = None
            self.notice(f"{REMOTE} is reachable again after {round((self.clock() - since) / 60)} min: the run goes on")

    def default_branch(self):
        if self.branch is None:
            head = self.vcs.symbolic_ref(f"refs/remotes/{REMOTE}/HEAD")
            name = head.split("/", 1)[1] if head else next(
                (n for n in ("main", "master") if self.vcs.rev_parse(f"refs/remotes/{REMOTE}/{n}", check=False)), None)
            if not name:
                raise Error(f"can't tell {REMOTE}'s default branch")
            self.branch = name
        return self.branch

    def data_rel(self):
        """The data root relative to the repo, "" when it is the repo's top, or None when it lives elsewhere (a separate
        data repo, local mode), so test it with `is None` and join paths to it with `os.path.join`. Read from the
        orchestrator's worktree once, the first time a step needs it."""
        if self.rel is None:
            root, top = os.path.realpath(self.project().root), os.path.realpath(self.orch)
            if root == top:
                self.rel = ("",)
            else:
                self.rel = (os.path.relpath(root, top),) if root.startswith(top + os.sep) else (None,)
        return self.rel[0]

    def covers(self, slug):
        """Whether this run may take on a PR of the task that it didn't pick: the user set the run's merge
        policy for its own tasks, not for those a live run has (adr: 2026-11-25-runs-share-a-repo-through-git)."""
        if self.in_scope(slug) or slug in self.run.get("left", {}):
            return True
        # A run over every task covers too what a run here left in progress when it ended: no run has it any more.
        return every_task(self.run) and bool(self.left_by(slug))

    def in_scope(self, slug):
        """Whether the task is in the scope the user gave the run: its targets' plans, or its task list."""
        if self.run["targets"]:
            for target in self.run["targets"]:
                if target not in self.list:
                    continue  # removed on main: `check_targets` pauses it, and `sdd ready --for` would fail
                if slug in self.plan(target):  # a reached target's is empty
                    return True
            return False
        return slug in (self.run["allowed"] or [])

    def runs(self):
        """(name, state) of each run of the repo here, this one as it last saved."""
        return self.store.sibling_runs()

    def left_by(self, slug):
        """The run here that left the task in progress when it ended, this run's own earlier start included, as `run_having`
        gives it; None when there is none, and for a stopped one's task that someone released and claimed since, or that this
        run's earlier start took on and let go."""
        found = self.last_left(slug)
        if found and is_stopped(found[2]):
            own = self.run.get("earlier", {}).get(slug) or {}
            if self.claimed_since(slug, found[0], found[2]) or (is_let_go(own) and had_since(own) > had_since(found[2])):
                return None
        return found

    def last_left(self, slug):
        mine = self.run.get("left", {}).get(slug)
        if mine is None or slug in self.run["tasks"]:
            return left_by_ended_run(self.runs(), slug, self.name)
        # A run that took the PR over after this run's earlier start has the newer record, even while it is going: the
        # question it held the PR on is the one the PR waits on.
        found = run_having(self.runs(), slug, self.name)
        if found and had_since(found[2]) > had_since(mine):
            return found
        # This run's own earlier start, which ended (only an ended run starts again), until this one takes the PR on. It is
        # newer than a run it took the PR over from, which never learns of that and still lists the task as it held it.
        return self.name, {"finished": True}, mine, False

    def waits_on(self, slug, left=None):
        """The open question the task's PR waits on: one that blocks the task, or the one the run that left it held it on."""
        held = (left or self.left_by(slug) or (None, None, {}))[2].get("held")
        if held and self.questions.get(held, {}).get("state") == "open":
            return held
        return next((q for q, info in self.questions.items() if info["state"] == "open" and slug in info["blocks"]), None)

    def adopt(self):
        """PRs of tasks in progress that this run covers and no run works on: held on a question now answered, left by a run
        here that ended, or added by the user. Looked at on every refresh, so an answer that lands mid-run is seen. The run
        that had the PR may still be going, so it is taken on only through the task's lock (adr: 2026-11-25-runs-share-a-repo-through-git)."""
        answered = {s for q in self.questions.values() if q["state"] == "answered" for s in q["blocks"]}
        take_on = self.run.get("take_on", [])
        self.slot_waits = set()
        for slug, info in self.list.items():
            t = self.run["tasks"].get(slug)
            if info["state"] != "in-progress" or (t and (not t["final"] or slug not in take_on)):
                continue
            if not (slug in answered or slug in take_on or self.left_by(slug)) or not self.covers(slug):
                continue
            found = run_having(self.runs(), slug, self.name)
            if found and found[3] and not found[2].get("held"):
                continue  # a run going here works on it, and holds its lock
            got = self.adopt_one(slug)
            if got == ("waits", "for a free slot") or got[0] == "later":
                self.slot_waits.add(slug)

    def adopt_one(self, slug, say=True):
        """Takes the open PR of a task in progress on, unless an open question still holds it. Returns what became of it:
        ("taken", PR), ("waits", why: an open question, no free slot, a worktree in the way), ("not", why: no single open
        PR, its lock is another run's), or ("later", None) when the remote couldn't tell. `say=False`: no notice of why not, which the caller gives."""
        left = self.left_by(slug)
        q = self.waits_on(slug, left)
        if q:
            return "waits", f"on question {q}: its PR is taken on once it's answered"
        if self.stopping() or not self.free_slot():
            return "waits", "for a free slot"
        held = left[2].get("held") if left else None
        # An answer the stopped run had already isn't news: sent again, it would start a fix round ahead of the PR's own next step.
        settled = (left[2].get("final") or {}).get("settled", []) if left else []
        answered = [held] if held and self.questions.get(held, {}).get("state") == "answered" else [
            q for q in self.answered_for(slug) if q not in settled]
        ended = left and ("which ended" if left[1].get("finished") else "which is going" if left[3] else "whose driver isn't running")
        why = (f"held on {', '.join(answered)}, now answered" if answered else
               f"left in progress by run {left[0] or '(unnamed)'}, {ended}" if left else "added to the run by you")
        try:
            prs = self.pr_find(slug)
        except Error:
            return "later", None
        if len(prs) != 1 and (prs or not stopped_before_pr(left)):
            return "not", self.cant_take(slug, no_single_pr(prs), say=say)
        taken = self.take_owner(slug, why)
        if taken is None:
            return "later", None
        if not taken:
            return "not", self.cant_take(slug, self.locked_by(self.holders[slug], prs), say=say)
        try:
            task = self.take_on_pr(slug, int(prs[0]), why) if prs else self.take_on_branch(slug, left[2])
        except errors.Unreachable:
            return "later", None  # the lock is this run's, so the next refresh goes on from here
        if not task:
            return "waits", f"on its worktree: {self.run['cant_take'][slug]}"
        task["inbox"] += [self.answer_line(q) for q in answered]
        if slug in self.run.get("take_on", []):
            self.run["take_on"].remove(slug)
        self.notice(f"{slug}: PR #{task['pr']} was {why}: resuming it" if prs else f"{slug}: {why}: a worker goes on from its branch", slug=slug)
        return "taken", task["pr"]

    def answered_for(self, slug):
        return [q for q, info in self.questions.items() if info["state"] == "answered" and slug in info["blocks"]]

    @staticmethod
    def locked_by(holder, prs):
        return f"{describe_holder(holder)} holds the lock of {f'PR #{prs[0]}' if prs else 'the task'}"

    def cant_take(self, slug, why, blocking=False, say=True):
        """Says once why the run can't take a task's PR on; each pass tries again."""
        if self.run.setdefault("cant_take", {}).get(slug) != why:
            self.run["cant_take"][slug] = why
            if say:
                what = "it" if stopped_before_pr(self.left_by(slug)) else "its PR"
                self.notice(f"{slug}: this run can't take {what} on: {why}", slug=slug, blocking=blocking)
        return why

    def take_reworks(self):
        """PRs the user sent back with a review of their own (`sdd orchestrate rework`). The request is a
        ref any run may see, so the PR is taken on only through the task's lock; the run that takes it
        deletes the request, and one no run covers stays for a run that does."""
        for ref, slug, rnd, comment in self.sent_back():
            t = self.run["tasks"].get(slug)
            if t and not t["final"]:
                # In flight here already: its next step follows the PR's markers, the user's review included.
                self.add_user_findings(t, comment)
                self.push(f":{ref}")
                continue
            if self.stopping() or len(self.in_flight()) >= self.settings["concurrency"] or not self.covers(slug):
                continue
            what = "findings" if comment else f"round {rnd} review"
            prs = quietly(self.pr_find, slug, default=[], failing=Error)
            if len(prs) != 1 or not self.take_owner(slug, f"your {what}"):
                continue
            t = self.take_on_pr(slug, int(prs[0]), f"sent back with your {what}")
            if t:
                self.add_user_findings(t, comment)
                self.push(f":{ref}")
                self.notice(f"{slug}: your {what} {'are' if comment else 'is'} on PR #{prs[0]}: a fix worker takes "
                            f"{'them' if comment else 'it'} on", slug=slug)

    def sent_back(self):
        """The rework requests on the remote, each as (ref, slug, round, None), or (ref, slug, None, comment) for findings that
        join a round no fix answered yet."""
        refs = [ref for _, ref in quietly(self.at(self.orch).ls_remote, REMOTE, f"{REWORK_REFS}*", retry=False, default=[])]
        found = []
        for ref in refs:
            slug, _, rest = ref[len(REWORK_REFS):].partition("/")
            found.append((ref, slug, None, rest[len(FINDINGS_REF):]) if rest.startswith(FINDINGS_REF) else (ref, slug, rest, None))
        return found

    def add_user_findings(self, t, comment):
        """Gives the next fix worker, and the re-review after it, the user's findings in a PR comment that isn't a review."""
        if not comment or comment in t.setdefault("user_findings", []):
            return  # None, or a request whose delete didn't land
        t["user_findings"].append(comment)
        where = f"the user's findings in PR comment {comment} (`sdd host comment-get {t['pr']} {comment}`)"
        t["inbox"].append(f"{where}: fix every one; one that can't be done as asked, or looks wrong, is a hold, not a rejection")
        t["for_review"].append(f"{where} are the user's review too: re-raise one the fixes don't do as asked")
        self.save()  # no marker on the PR says it: lost if the driver died with the request deleted and this not saved

    def push(self, refspec, path=None, lease=None):
        """Pushes `refspec` from `path` (the orchestrator's worktree when not given), once: a push the remote turned back,
        or couldn't be reached for, is for the caller to see, as git's error; None when it landed."""
        try:
            self.at(path or self.orch).push(REMOTE, refspec, lease=lease, retry=False)
        except VcsError as e:
            return e
        return None

    def take_on_pr(self, slug, pr, why):
        """Takes an open PR on in this run, after its lock (`take_owner`) is this run's; None, with a notice, when the
        task's worktree can't be had."""
        quietly(self.vcs.fetch, REMOTE, slug, retry=False)
        left = (newest_record(self.every_run(), slug) or (None, None, {}))[2]
        stopped = left if is_stopped(left) else {}
        kept = quietly(self.stopped_work, slug, stopped, failing=Error)
        wt, problem = self.worktree_to_take(slug)
        if problem:
            return self.not_taken(slug, problem)
        if stopped.get("merging"):
            # Asked under the stopped run's policy: this one's decides, and a fix pushed now mustn't land unreviewed.
            self.cancel_merge(pr)
        task = self.taken_on(slug, wt, pr)
        if kept:
            task["kept_work"].append(kept)
        # A PR that needs no fix merges with no agent told of it: the report names it either way.
        task["report"] += [line for line in (f"kept={k}" for k in task["kept_work"]) if line not in task["report"]]
        return task

    def take_on_branch(self, slug, left):
        """Takes on a task a stopped run left before its PR was opened, `left` being its record, after the task's lock is
        this run's: a worker goes on from the task's branch, as a retake of a dropped one does (`resume_point`), with the
        claim as it is. None, with a notice, when the branch or its worktree waits for the user."""
        try:
            point, problem = self.resume_point(slug)
            if problem:
                return self.not_taken(slug, problem)
            if point:
                resume = self.resume_lines(slug, point["head"], self.resume_on(slug, point), left)
            else:
                resume = self.branch_at_main(slug, False, left)
        except errors.Unreachable:
            raise
        except FAILED as e:
            return self.not_taken(slug, f"its earlier attempt couldn't be resumed: {str(e).splitlines()[0]}")
        task = self.taken_on(slug, self.worktree(slug))
        task["resume"] = resume
        return task

    def not_taken(self, slug, problem):
        self.push(f":{self.owner_ref(slug)}")
        self.cant_take(slug, problem, blocking=True)

    def stopped_work(self, slug, stopped):
        """What a stopped run (`stopped`, its record) kept of its last agent's work that the PR doesn't have (a WIP commit,
        commits the run's setting kept here), as a line for the report and the next fix worker; None when there is nothing. It is
        archived, and the task's branch freed for the PR's head: a stop hands the work to the next run, so unlike a drop's
        it isn't the user's to settle."""
        head = (stopped.get("kept") or {}).get("head")
        on_pr = self.vcs.rev_parse(f"refs/remotes/{REMOTE}/{slug}", check=False)
        if not head or not on_pr or not self.vcs.rev_parse(f"{head}^{{commit}}", check=False) or self.is_ancestor(head, on_pr):
            return None
        archived, branch = self.archive(slug, head), f"refs/heads/{slug}"
        # Moved since, or checked out somewhere, it is someone's: `worktree_to_take` says what it waits for.
        if self.vcs.rev_parse(branch, check=False) == head and branch not in [ref for _, ref in self.worktrees()]:
            self.vcs.branch_delete(slug)
        return (f"the run that had this PR was stopped, and what its last agent left that isn't on the PR is kept as {archived} "
                f"(`git log -p {on_pr[:12]}..{archived}`)")

    def taken_on(self, slug, wt, pr=None):
        """The record of a task taken on where a run left it, once its lock is this run's."""
        old = self.run["tasks"].get(slug)
        task = self.new_task(slug, wt)
        if old:
            task["earlier"] = old.get("earlier", []) + ([old["final"]] if old["final"] else [])
        task.update(pr=pr, seen_in_progress=True, owner_ref=self.owner_ref(slug), report=old["report"] if old else [], taken_at=self.clock())
        if old:
            # Held on a question, dropped or left to the user: the wait since then was on the user, and the task goes on from where it was.
            since = old.get("held_since") or (old["final"] or {}).get("at")
            task.update(started=old["started"], agents=old.get("agents", []),
                        user_seconds=old.get("user_seconds", 0) + (self.clock() - since if since else 0))
        task.update(self.unapplied(slug, pr, old))
        self.run.get("cant_take", {}).pop(slug, None)
        if self.run["allowed"] is not None and slug not in self.run["allowed"]:
            self.run["allowed"].append(slug)  # in progress at the start, so not in the list: released later, it is the run's to start
        return task

    def unapplied(self, slug, pr, old=None):
        """What no agent got to apply to the PR, for the task's new record: nothing on the PR says it, which could then be
        approved without it. From the newest record a run on this machine has of the task, this run's `old` one included."""
        others = [state for name, state in self.runs() if name != self.name]
        records = [old] if old else []
        records += [state[k][slug] for state in [self.run, *others] for k in ("left", "let_go") if (state.get(k) or {}).get(slug)]
        records += [state["tasks"][slug] for state in others if (state.get("tasks") or {}).get(slug)]
        # A run that gave the task up as taken knows less of it than the one that took it.
        t = max(records, key=lambda t: ((t.get("final") or {}).get("state") != "taken", had_since(t)), default={})
        if t.get("pr") not in (None, pr):
            return {}  # an earlier attempt's PR
        lines = {k: list(t.get(k) or []) for k in ("inbox", "for_fix", "for_review", "disputed", "drop_reason", "kept_work")}
        agent, unread = t.get("agent"), None
        if agent:
            # It may have outlived its driver and done its step, which `reap` then applies as its own run would have;
            # whether a `noop=` ends the round is `noop_refused`'s to say.
            report = parse_report(self.runner.result(agent["log"]))
            if did_its_step(agent["role"], report) and first(report, "noop") is None:
                # A triage verdict is on a step its own run failed, and a worker's report of another PR is an earlier attempt's.
                if agent["role"] != "triage" and (agent["role"] != "worker" or pr_number(first(report, "pr")) == pr):
                    # Its pid may be another process's by now, and its probes were in the checkout its run had.
                    unread = {**agent, "pid": None, "probe_base": None}
                agent = None
        for step in (t.get("redo"), agent):  # waiting to run again, or cut short with its run
            self.hand_back(lines, step or {})
        final = t.get("final") or {}
        if final.get("state") == "dropped" and final.get("reason"):
            lines["drop_reason"] = [final["reason"]]
        return {**lines, "agent": unread, "disputed_review": t.get("disputed_review"), "holding": t.get("holding"),
                "pushes": list(t.get("pushes") or ()), "user_findings": list(t.get("user_findings") or ()),
                "changed_on_main": dict(t.get("changed_on_main") or {})}

    def worktree_to_take(self, slug):
        """Where to take the task's PR on, as (path, None), or (None, why) when something in the way is the user's. A
        worktree a run left at the task's path (an ended one, say) is reused when it is clean and on the branch at the PR's
        head, else removed; one with work that isn't pushed, or the branch checked out anywhere else, waits for the user."""
        wt, branch = self.worktree(slug), f"refs/heads/{slug}"
        head = self.vcs.rev_parse(f"refs/remotes/{REMOTE}/{slug}", check=False) or ""
        for path, checked_out in self.worktrees():
            here = os.path.realpath(path) == os.path.realpath(wt)
            if not here and checked_out != branch:
                continue
            if not self.vcs.is_dir(path):
                self.vcs.worktree_prune()
                continue
            if not here:
                return None, f"its branch is checked out in {path}: the run takes it on once that checkout is on another branch or removed"
            status = quietly(self.at(path).status_porcelain)
            unpushed = quietly(self.at(path).log, "HEAD", not_on_remote=REMOTE, limit=1)
            if status is None or status.strip() or unpushed:
                return None, (f"the worktree {path} has work that isn't pushed: save what you need from it, then "
                              f"`git worktree remove --force {path}` lets the run take it on")
            if checked_out == branch and self.at(path).rev_parse("HEAD") == head:
                return path, None
            try:
                self.vcs.worktree_remove(path, force=False)
            except VcsError as e:
                return None, f"the worktree {path} couldn't be removed: {last_line(e)}"
        # A dropped attempt's clean worktree is removed, but its branch keeps what it never pushed (`keep_work`'s WIP commit,
        # say), which the reset below would lose.
        if quietly(self.vcs.log, branch, not_on_remote=REMOTE, limit=1):
            return None, (f"the local branch {slug} has commits that aren't pushed: `git push {REMOTE} {slug}` puts them on the PR, "
                          f"`git branch -D {slug}` drops them, and either lets the run take it on")
        self.vcs.make_dir(self.wt_root)
        try:
            self.vcs.worktree_add(wt, f"{REMOTE}/{slug}", branch=slug)
        except VcsError as e:
            return None, f"its worktree {wt} couldn't be created: {last_line(e)}"
        return wt, None

    def worktrees(self):
        """(path, checked-out ref or None) of each worktree of the repo."""
        return self.vcs.worktree_list()

    @staticmethod
    def owner_ref(slug):
        return f"{OWNER_REFS}{slug}"

    @property
    def me(self):
        return run_id(self.name)

    def take_owner(self, slug, why):
        """The lock of the task's open PR, held by the run working on it: a commit unique to this run
        pushed without force to a ref named after the task, so of two runs taking the PR on, for
        whatever reason, only the first push lands. True when this run has it, False when another
        one does (named in `holders`), None when the remote couldn't tell (the next pass tries again).
        A lock a gone run of this machine left is taken over: a task whose run is dead belongs to no run."""
        ref = self.owner_ref(slug)
        orch = self.at(self.orch)
        commit = orch.commit_tree(orch.mktree(), f"{self.me} takes {slug} on: {why} ({uuid.uuid4().hex[:8]})")
        if self.push(f"{commit}:{ref}") is None:
            return True
        holder, sha = self.lock_holder(ref)
        if holder is None:
            return None
        self.holders[slug] = holder
        if holder == self.me:
            return True  # taken by this run already, before a restart lost that it had
        if not self.lock_left(holder, slug):
            return False
        return True if self.push(f"{commit}:{ref}", lease=(ref, sha)) is None else None

    def lock_holder(self, ref):
        """(`<host>:<run>` that holds the lock, its commit), or (None, None) when the remote couldn't tell. Read by its
        commit, never through FETCH_HEAD: an `add` in the user's terminal reads locks in this worktree while the driver does."""
        orch = self.at(self.orch)
        sha = [sha for sha, _ in quietly(orch.ls_remote, REMOTE, ref, retry=False, default=[])][:1]
        if not sha or quietly(orch.fetch, REMOTE, ref, retry=False, fetch_head=False, default=False) is False:
            return None, None
        subject = quietly(orch.log, sha[0], "%s", limit=1)
        return ((subject or [""])[0].split(" ", 1)[0], sha[0]) if subject is not None else (None, None)

    def out_of_reach(self, slug):
        """Why `adopt_one` couldn't take the task's PR on, read without taking its lock: no single open PR, or a lock
        `take_owner` wouldn't get. None when it could, and when the remote couldn't tell."""
        try:
            prs = self.pr_find(slug)
        except Error:
            return None
        if len(prs) != 1 and (prs or not stopped_before_pr(self.left_by(slug))):
            return no_single_pr(prs)
        holder = self.lock_holder(self.owner_ref(slug))[0]
        if not holder or holder == self.me or self.lock_left(holder, slug):
            return None
        return self.locked_by(holder, prs)

    def had_by_others(self, slug, t):
        """Whether `t`, this run's record of the task, is of one its stop left for the next run that isn't any more: someone
        released and claimed it since, or another run took it on and let it go."""
        return is_stopped(t) and (self.let_go_since(slug, t) or self.claimed_since(slug, self.name, t))

    def give_up_waiting(self):
        """What this run's earlier start left stopped and others had while it waited to be taken on (for a slot, for its branch)
        isn't the run's any more, as if `start` had found it so. One the run had since waits because the user added it."""
        left = self.run.get("left", {})
        for slug in [s for s in self.run.get("take_on", []) if s in left and s not in self.run["tasks"]]:
            if self.had_by_others(slug, left[slug]):
                self.run["take_on"].remove(slug)
                self.run.setdefault("earlier", {})[slug] = left.pop(slug)
                if slug in self.run.get("from_left", []) and slug in (self.run["allowed"] or []):
                    self.run["allowed"].remove(slug)

    def let_go_since(self, slug, t):
        """Whether another run here took the task over since `t`, this run's record of it, and then let it go (left it to the
        user, dropped it)."""
        newest = newest_record(self.runs(), slug, self.name)
        return bool(newest) and had_since(newest[2]) > had_since(t) and is_let_go(newest[2])

    def claimed_since(self, slug, name, t, claimed=None):
        """Whether main's claim of the task (`claimed`, else as last refreshed) isn't the one it had when run `name`'s part in it
        ended, `t` being that run's record: someone released it and claimed it, which before its PR only the claim says."""
        claimed = claimed or self.list.get(slug, {}).get("claimed")
        before = self.claim_at_drop(slug, t)
        return bool(claimed) and (claimed != before if before else claim_run(claimed) != run_id(name))

    def still_mine(self, slug):
        """Whether a task this run's earlier start left to the user is still this run's: main's claim names it, and its lock
        is this run's or nobody's. A PR someone took on since, or a task claimed anew, isn't the run's to take back."""
        return claim_run(self.list[slug].get("claimed")) == self.me and self.lock_holder(self.owner_ref(slug))[0] in (None, self.me)

    def lock_left(self, holder, slug):
        """Whether the lock's holder is a run of this machine that is gone: ended, or with neither its driver nor the
        task's agent running. A run whose state isn't found may be another clone's, so it isn't taken for gone."""
        host_name, _, name = holder.rpartition(":")
        if host_name != socket.gethostname() or not RUN_NAME_RE.match(name):
            return False
        state = dict(self.runs()).get(name)
        if state is None:
            return False
        return bool(state.get("finished")) or not (alive(state.get("pid")) or self.agent_running(state, slug))

    def check_locks(self):
        """A task this run works on whose lock another run took over while this run's driver wasn't running (`lock_left`)
        is that run's now: it ends here as taken, its worktree left to that run."""
        mine = {t["owner_ref"]: slug for slug, t in self.tasks(active=True) if t.get("owner_ref")}
        if not mine:
            return
        listed = quietly(self.at(self.orch).ls_remote, REMOTE, f"{OWNER_REFS}*", retry=False)
        if listed is None:
            return
        remote = {ref: sha for sha, ref in listed}
        for ref, slug in mine.items():
            t = self.run["tasks"][slug]
            if not remote.get(ref) or remote[ref] == t.get("owner_sha"):
                continue
            holder, sha = self.lock_holder(ref)
            if holder == self.me:
                t["owner_sha"] = sha
            elif holder:
                t["owner_ref"] = None  # the other run's to free
                self.finalize(slug, "taken", f"{describe_holder(holder)} took PR #{t['pr']} on while this run's driver wasn't running",
                              keep_worktree=True)
                self.notice(f"{slug}: {self.run['tasks'][slug]['final']['reason']}", slug=slug)

    def check_claims(self):
        """A task this run works on with no PR yet that another run here took since (`free_left_claim`, while this run's
        driver wasn't running) is that run's now: it ends here as taken, its worktree left to that run, as `check_locks` does
        for a PR. Before a PR, no lock says so, only that run's pick of the task being after this one (`picked_at`: a task
        a run takes again keeps the `started` of its first pick)."""
        runs, picked = self.runs(), lambda task: task.get("picked_at", had_since(task))
        for slug, t in list(self.tasks()):
            each = [] if t["pr"] else [r for r in (newest_record([run], slug, self.name) for run in runs) if r]
            other = max(each, key=lambda r: picked(r[2]), default=None)  # by pick too: `newest_record` goes by `started`
            if other and picked(other[2]) > picked(t):
                who = f"run {other[0]}" if other[0] else "an unnamed run"
                self.finalize(slug, "taken", f"{who} took it on while this run's driver wasn't running", keep_worktree=True)
                self.notice(f"{slug}: {t['final']['reason']}", slug=slug)

    def release_owner(self, t):
        # `resume_ref`: the lock of a driver from before per-task locks, for a task in flight across the upgrade.
        # A delete that didn't land keeps the field, and `refresh` tries again: a lock left behind blocks the PR.
        for key in ("owner_ref", "resume_ref"):
            if t.get(key):
                failed = self.push(f":{t[key]}")
                if failed is None or "remote ref does not exist" in failed.detail:
                    t[key] = None

    # --- state -------------------------------------------------------------------------------

    def save(self):
        self.store.write("run.json", self.run)

    def notice(self, text, slug=None, blocking=False, ping=None):
        self.run["notices"].append({"at": self.clock(), "text": text, "slug": slug, "blocking": blocking})
        del self.run["notices"][:-200]
        if blocking if ping is None else ping:
            self.notifier.ping(text)

    def new_task(self, slug, wt):
        task = {"worktree": wt, "pr": None, "checks": None, "agent": None, "session": None, "attempts": {}, "inbox": [], "for_fix": [],
                "for_review": [], "disputed": [], "kept_work": [], "held": None, "merge_returns": 0, "approved": False, "queued": False, "merging": None,
                "final": None, "report": [], "seen_in_progress": False, "owner_ref": None, "started": self.clock(), "agents": [],
                "held_since": None, "user_seconds": 0, "changed_on_main": {}, "picked_at": self.clock(),
                "after": sorted(self.list[slug]["after"]) if slug in self.list else None}
        self.run["tasks"][slug] = task
        return task

    def worktree(self, slug):
        return os.path.join(self.wt_root, slug)

    def tasks(self, *, active=None):
        for slug, t in self.run["tasks"].items():
            if t["final"]:
                continue
            if active is True and t["held"]:
                continue
            yield slug, t

    def in_flight(self):
        return [slug for slug, _ in self.tasks(active=True)]

    def load_data(self):
        """Reads main as the orchestrator's worktree has it, once: the tasks, questions, plans and blockers the driver
        looks at until the next refresh all come from this snapshot."""
        self.snap = None
        snap = self.data()
        self.list = {t["slug"]: t for t in plain(self.call(["sdd", "list"], ops.list_tasks, snap.files))}
        self.questions = {q["slug"]: q for q in plain(self.call(["sdd", "questions", "--all"], ops.questions, snap.files, include_all=True))}

    def ready(self, target=None):
        """What `sdd ready [--for target] --json` prints, from the snapshot."""
        return plain(self.call(["sdd", "ready", *(["--for", target] if target else [])], ops.ready, self.data(), target))

    def closure(self, target):
        return sorted(self.ready(target).get("closure") or [])

    def plan(self, slug):
        """`closure`, kept until the next refresh."""
        if slug not in self.closures:
            self.closures[slug] = set(self.closure(slug))
        return self.closures[slug]

    # --- the loop ----------------------------------------------------------------------------

    def tick(self):
        """One pass: refresh what main says when due, read agents that ended, move every task one
        step, fill free slots. Returns True once the run is over."""
        control = self.store.control()
        if any(k in control for k in CONTROL_ON_REFRESH):
            self.last_refresh = None  # applied against main as it is now, so a task planned a moment ago is found
        if "concurrency" in control:
            self.apply_concurrency()
        if control.get("stop_now") and not self.run.get("stopping_now"):
            self.run["stopping_now"] = True
            for slug, t in self.tasks():
                if t["agent"]:
                    self.runner.stop(t["agent"]["pid"])
        now = self.clock()
        if self.last_refresh is None or now - self.last_refresh >= REFRESH_SECONDS:
            try:
                self.refresh()
                self.last_refresh = now
            except errors.Unreachable as e:
                self.unreachable(e)
        for slug, t in list(self.tasks()):
            self.guard(slug, self.reap, slug, t)
        self.tell_usage_limit()
        for pr in list(self.run.get("withdrawals", [])):
            self.withdraw_merge(pr)
        for slug, t in list(self.tasks()):
            if t.get("merging") and not self.in_triage(t):
                self.guard(slug, self.check_merge, slug, t)
        if not self.stopping() and not self.run.get("unreachable"):
            for slug, t in list(self.tasks()):
                if not t["agent"] and slug not in control.get("paused", []):
                    self.guard(slug, self.advance, slug, t)
            for slug, t in list(self.tasks()):
                if t["queued"] and not t.get("merging") and not self.in_triage(t):
                    self.guard(slug, self.request_merge, slug, t)
            self.fill_slots()
        self.write_status()
        self.save()
        if self.finish_if_done():
            return True
        # A stopping run takes no `add`, and a stopped one says nothing of what never started.
        if not self.stopping() and self.announce_needs():
            self.write_status()
        self.save()
        return False

    def stopping(self):
        control = self.store.control()
        return bool(control.get("stop") or control.get("stop_now"))

    def apply_concurrency(self):
        taken = []
        self.store.update_control(lambda c: taken.append(c.pop("concurrency")))
        old, self.settings["concurrency"] = self.settings["concurrency"], taken[0]
        self.notice(f"concurrency {taken[0]}, was {old}")
        self.save()  # off the control file already: a driver dying later in the pass would lose it

    def apply_control(self):
        """Scope changes the commands asked for, against main as the refresh just read it, a pending `targets` before
        a pending `add`; they are taken off `control.json` once applied."""
        taken = {}

        def take(c):
            taken.update(targets=c.pop("targets", None), resumed=c.pop("continue", []), added=c.pop("add", []),
                         forced=c.pop("force", {}), chosen=c.pop("chosen", {}))

        self.store.update_control(take)
        if taken["targets"] is None and not taken["resumed"] and not taken["added"]:
            return
        self.closures = {}
        if taken["targets"] is not None:
            old, new = self.run["targets"], {}
            for target in taken["targets"]:
                try:
                    new[target] = old.get(target) or {"baseline": self.closure(target), "seen": None, "paused": False, "reached": False}
                except Failure:
                    self.notice(f"target {target} isn't a task on main: left out")
            self.run["targets"], self.settings["targets"] = new, list(new)
            if new:
                self.run["allowed"] = None
            self.notice(f"targets now: {', '.join(new) or 'none'}")
        for target in taken["resumed"]:
            info = self.run["targets"].get(target)
            if not info:
                self.notice(f"continue {target}: not a target of this run")
                continue
            try:
                info.update(baseline=self.closure(target), paused=False, seen=None)
                self.notice(f"target {target} continues from its plan as it now stands")
            except Failure:
                self.notice(f"continue {target}: it isn't a task on main")
        if taken["added"]:
            self.add(taken["added"], taken["forced"], taken["chosen"])

    def add(self, slugs, forced=None, chosen=None):
        """Tasks the user added (`sdd orchestrate add`), taken in as the run's start command would have: as targets
        after its own, or into its task list. Only the user's command grows a run (adr: 2026-11-28-a-deterministic-driver-runs-orchestration)."""
        if self.stopping():
            self.notice(f"not added, the run is stopping: {', '.join(slugs)}")
            return
        added, refused, waiting, rechosen = [], [], [], []
        for slug in slugs:
            why = self.not_addable(slug)
            # In the run and not started: the add only says where it starts.
            if why and chosen and slug in chosen and slug not in self.run["tasks"] and self.list.get(slug, {}).get("state") in ("todo", "tech-debt", "bug"):
                self.run.setdefault("chosen", {})[slug] = chosen[slug]
                rechosen.append(slug)
                continue
            if why and forced and slug in forced and slug in self.run.get("forced", {}):
                self.run["forced"][slug] = forced[slug]  # still waiting for a slot: the newer confirmation stands
                rechosen.append(slug)
                continue
            if why:
                refused.append(f"{slug} {why}")
                continue
            listed = slug in (self.run["allowed"] or []) and not self.skips_for_needs(slug)  # taking its PR on lists it too
            if chosen and slug in chosen:
                self.run.setdefault("chosen", {})[slug] = chosen[slug]
            if forced and slug in forced:
                self.run.setdefault("forced", {})[slug] = forced[slug]  # taken by the pick, which checks it again
            elif self.list[slug]["state"] == "in-progress":
                # Its open PR is taken on through the task's lock: now, or once what holds it is gone.
                kind, text = self.adopt_one(slug, say=False)
                if kind == "not":
                    refused.append(f"{slug}: this run can't take its PR on: {text}")
                    continue
                if kind != "taken":
                    self.run.setdefault("take_on", []).append(slug)
                    waiting.append(f"{slug} {text or 'for the remote to say who holds its lock'}")
            elif slug in self.run["tasks"]:
                self.run["tasks"][slug]["retake"] = "added by you"
            if self.run["targets"]:
                if slug not in self.run["targets"]:
                    self.run["targets"][slug] = {"baseline": self.closure(slug), "seen": None, "paused": False, "reached": False}
                    self.settings["targets"].append(slug)
            elif not listed:
                self.run["allowed"] = list(dict.fromkeys((self.run["allowed"] or []) + [slug]))
                self.run.setdefault("added", []).append(slug)  # as if named at start: its `needs` don't skip it
            added.append(slug)
        kind = (" as targets" if len(added) > 1 else " as a target") if self.run["targets"] else ""
        lines = [f"added {', '.join(added)}{kind}"] if added else []
        if rechosen:
            lines.append(f"the start you chose is set for {', '.join(rechosen)}")
        if waiting:
            lines.append(f"waiting: {'; '.join(waiting)}")
        if refused:
            lines.append(f"not added: {'; '.join(refused)}")
        new = [s for s in added if s not in self.run["tasks"]]  # the budget already counted the others
        if new and self.over_budget():
            lines.append(f"the run's budget is spent: {'the added tasks' if new == added else ', '.join(new)} won't start")
        self.notice(". ".join(lines[:1] + [line[0].upper() + line[1:] for line in lines[1:]]))

    def not_addable(self, slug):
        task = self.list.get(slug)
        if not task:
            return "isn't a task on main"
        if task["state"] == "done":
            return "is done already"
        t = self.run["tasks"].get(slug)
        if task["state"] == "in-progress":
            # Covering it isn't having it: an add takes its PR on, unless this run or one going here works on it.
            if (t and not t["final"]) or slug in self.run.get("take_on", []) or slug in self.run.get("forced", {}):
                return "is in the run already"
            found = run_having(self.runs(), slug, self.name)
            return self.held_outside(slug, task)["text"] if found and found[3] else None
        if t and t["final"] and t["final"]["state"] != "merged":
            return None  # let go, and nobody has it: the add has the run take it again
        # Not `covers`: a task an ended run here left is the run's to take on, yet only an add puts it in the run's scope.
        # One the run skips for its `needs` is in scope without being taken: an add names it.
        if t or slug in self.run["targets"] or (self.in_scope(slug) and not self.skips_for_needs(slug)):
            return "is in the run already"
        return None

    def skips_for_needs(self, slug):
        return bool(self.list.get(slug, {}).get("needs")) and slug not in self.named()

    def holder(self, slug):
        """The run here other than this one that has the task (`run_having`), else the ended run that left it (`left_by`)."""
        # A PR this run's earlier start left goes by the newer of its record and another run's, as adopting it does.
        mine = slug in self.run.get("left", {}) and slug not in self.run["tasks"]
        found = None if mine else run_having(self.runs(), slug, self.name)
        return found if found and found[3] else self.left_by(slug)

    def left_to_others(self, slug):
        """What `held_outside` says of a task in progress the run leaves to whoever has it: a run going here, or none here
        (a session's claim, another machine's run). None for one the run takes on: a PR the user sent back (`take_reworks`),
        or what a run here left, or holds on a question while this one is to take it on, unless its PR is out of reach."""
        t = self.run["tasks"].get(slug)
        if t and not t["final"]:
            return None
        take_on = slug in self.run.get("take_on", [])
        found, cant = self.holder(slug), None
        # Being in `take_on` isn't enough: a run started again lists there all it left, whoever has it now. From a run
        # going here, `adopt` takes only what that run holds on a question.
        if found and (not found[3] or (take_on and found[2].get("held"))):
            cant = self.out_of_reach(slug)
            if not cant:
                return None
        elif not found and (take_on or slug in [s for _, s, *_ in self.sent_back()]):
            return None
        return self.held_outside(slug, self.list[slug], cant=cant)["text"]

    def refuse_outside_prereqs(self, given, verb):
        """Fails when a given task waits on a prerequisite the run won't work on: out of its scope, skipped for its
        `needs`, or in progress and not the run's to take on (`left_to_others`). The run would wait on it, blocked until
        someone else does it; taking scope it can't finish on its own is the user's call, made with --allow-outside-prereqs
        (rule: 2026-10-31-the-user-owns-the-decisions). `verb`: the command, start or add."""
        name = "name it too" if verb == "start" else "add it too"
        blocks = []
        prereqs = {slug: sorted(self.plan(slug) - {slug}) for slug in given}
        # Once per prerequisite, however many given tasks wait on it: it asks the remote.
        left = {p: self.left_to_others(p) for p in sorted(set().union(*prereqs.values()))
                if self.list[p]["state"] == "in-progress" and p not in self.run.get("forced", {})}
        for slug in given:
            rows = []
            for p in prereqs[slug]:
                task = self.list[p]
                # Naming or targeting it doesn't take it from whoever has it.
                if left.get(p):
                    rows.append(f"{p}: {left[p]} (wait for it, or pass --allow-outside-prereqs)")
                    continue
                needs = task["needs"] if task["state"] != "in-progress" and self.skips_for_needs(p) else []
                skipped = f"skipped for its needs ({', '.join(needs)})"
                if not self.covers(p):
                    # Targeting the task puts its plan in scope, yet `needs` would still skip this one.
                    target = "" if needs or verb != "start" or self.run["targets"] else f", or use --target {slug}"
                    rows.append(f"{p}: {task['state']}, not in the run{', and ' + skipped if needs else ''} ({name}{target})")
                elif needs:
                    rows.append(f"{p}: {skipped} ({name})")
            if rows:
                blocks.append(f"{slug} waits on prerequisites outside the run:\n" + "\n".join(f"  {r}" for r in rows))
        if blocks:
            raise Error("\n".join(blocks) + f"\nor pass --allow-outside-prereqs to {verb} anyway: the run waits for them")

    def guard(self, slug, fn, *args):
        """Runs one step of a task; a command, git or an `sdd` operation failing in it goes to triage instead of stopping
        the run, and the remote out of reach to `unreachable`."""
        try:
            fn(*args)
        except errors.Unreachable as e:
            self.unreachable(e)  # the step runs again once the remote is back
        except Error as e:
            if isinstance(e, VcsError) and NETWORK_RE.search(e.detail):
                self.unreachable(e)
                return
            cmd, output = failure_of(e)
            t = self.run["tasks"][slug]
            key = f"triage:{fn.__name__}"
            t["attempts"][key] = t["attempts"].get(key, 0) + 1
            if t["attempts"][key] > 1:
                self.drop(slug, f"{fn.__name__} failed again after triage: {str(e).splitlines()[0]}")
                return
            name = f"{slug}-failure-{len(t['attempts'])}.log"
            self.store.write_text(f"agents/{name}", f"$ {' '.join(cmd)}\n{output}")
            log = self.store.agent_log_path(name)
            self.dispatch(slug, "triage", self.triage_prompt(slug, fn.__name__, cmd, log),
                          cwd=t["worktree"] if self.vcs.is_dir(t["worktree"]) else self.orch, step=fn.__name__)

    def refresh(self):
        old = self.run["main_seen"]
        self.closures = {}
        self.fetch(self.orch)
        orch = self.at(self.orch)
        new = orch.rev_parse(f"{REMOTE}/{self.default_branch()}")
        changed = []
        rel = self.data_rel()
        if new != old and rel is not None:
            # Modified only: a claim adds the task's file to in-progress, which isn't a change to the task.
            changed = orch.diff_names(old, new, os.path.join(rel, "tasks/in-progress/"), os.path.join(rel, "specs/"), modified=True)
        self.restore_orchestrator_worktree(new)
        self.run["main_seen"] = new
        self.load_data()
        self.give_up_waiting()  # ahead of the adds: one of such a task has the run take it on all the same
        self.apply_control()
        obstructed = self.run.get("obstructed", {})
        for slug, old in list(obstructed.items()):
            if self.held_elsewhere(slug):
                del obstructed[slug]  # no longer the user's to clear: the pick skips it
                continue
            try:
                why = self.resume_point(slug, act=False, choice=self.run.get("chosen", {}).get(slug))[1]
            except errors.Unreachable:
                raise
            except FAILED as e:
                why = f"its earlier attempt couldn't be looked at: {str(e).splitlines()[0]}"
            if not why:
                del obstructed[slug]
            elif why != old:
                self.obstruct(slug, why)
        elsewhere = self.run.get("elsewhere", {})
        for slug in list(elsewhere):
            if not self.run_elsewhere(slug):
                del elsewhere[slug]  # let go before a claim: the pick takes it, a claim since then skips it
        self.check_locks()
        self.check_claims()
        for slug, t in list(self.tasks()):
            self.check_task_on_main(slug, t, changed, rel, new)
        for slug, t in self.run["tasks"].items():
            if (t["final"] or {}).get("state") in LEFT_TO_USER and t["pr"]:
                self.follow_left_pr(slug, t)
        for slug, t in self.run["tasks"].items():
            if t["final"] or t["held"]:
                self.release_owner(t)
            if t.get("dropped_on") and self.list.get(slug, {}).get("state") == "in-progress":
                t["dropped_on"].update(claimed=True, unseen=False)  # also a claim that landed after the run let it go: ready again means released
            if (t["final"] or {}).get("state") == "taken" and not self.lost_again(t):
                # That claim may never land, so once the task is ready the pick looks for it, as for any task. Not twice in a
                # row: a worker that keeps reporting a claim nobody has would start again on every refresh.
                t["retake"] = "the claim it was lost to is gone"
        if not self.stopping():
            self.resume_answered_holds(advance=False)  # ahead of reworks and adoptions: the pass's `advance` starts them
        self.take_reworks()
        self.adopt()
        self.check_targets()
        self.run.pop("skipped", None)  # last: a refresh the remote cuts off leaves them skipped, as nothing is picked after it

    def check_task_on_main(self, slug, t, changed, rel, main):
        info = self.list.get(slug)
        if info and info["state"] == "in-progress":
            t["seen_in_progress"] = True
        if t["seen_in_progress"] and (not info or info["state"] != "in-progress") and not t["queued"]:
            if info and info["state"] == "done" and self.pr_merged(t):
                self.finish_merged(slug, t)  # merged by a driver that died before saving it, or by hand
                return
            self.drop(slug, "the task was moved out of in-progress or removed on main by someone else")
            return
        if not info:
            return
        unmet = [p for p in info["after"] if self.list.get(p, {}).get("state") != "done"]
        if unmet and t["seen_in_progress"]:
            self.drop(slug, f"it gained unfinished prerequisites on main ({', '.join(unmet)}): that is re-planning")
            return
        mine = set() if rel is None else {os.path.join(rel, "tasks/in-progress", f"{slug}.md")} | {os.path.join(rel, "specs", f"{s}.md") for s in info["spec"]}
        # Whether the branch has a change is known only once the worker has pushed it: `forward_changes` decides at dispatch.
        changes = t.setdefault("changed_on_main", {})
        for path in mine & set(changed):
            changes[path] = (quietly(self.at(self.orch).log, main, "%H", limit=1, path=path) or [""])[0]

    def answered_hold(self, t):
        q = t["held"]
        return q if q and self.questions.get(q, {}).get("state") == "answered" else None

    def resume_held(self, slug, t, q):
        """Takes back on a PR this run held on question `q`, now answered, unless another run took it over meanwhile."""
        # A run here that took the PR over while it was held has it now, though the lock is free again (held, left to the user).
        other = newest_record(self.runs(), slug, self.name)
        if other and had_since(other[2]) > had_since(t):
            who = f"run {other[0]}" if other[0] else "an unnamed run"
            self.finalize(slug, "taken", f"question {q} is answered, but {who} took PR #{t['pr']} over while it was held", keep_worktree=True)
            return
        taken = self.take_owner(slug, f"held on {q}, now answered")
        if taken is None:
            return
        if not taken:
            # Its worktree stays: the run that took the PR on may be on this machine, working in it.
            self.finalize(slug, "taken", f"question {q} is answered, and another run took PR #{t['pr']} on", keep_worktree=True)
            return
        t["held"], t["owner_ref"] = None, self.owner_ref(slug)
        if t.get("held_since"):
            t["user_seconds"] = t.get("user_seconds", 0) + self.clock() - t["held_since"]
            t["held_since"] = None
        t["inbox"].append(self.answer_line(q))
        self.notice(f"{slug}: question {q} is answered; a fix worker takes the PR on", slug=slug)

    def answer_line(self, q):
        return f"held question {q} is answered on main: its Answer section (`sdd show {q}` names the file) is the decision to apply"

    def forward_changes(self, slug, t):
        """Sends a fix worker the changes on main to the task's file and specs that the PR's head doesn't have: a change
        merged before the branch started is in it already, and a fix round for it finds nothing to do (2026-12-07).
        By commit, not by content: a task may change a spec it links. Once sent, a change is an inbox line."""
        changes = t.get("changed_on_main")
        if not changes:
            return
        t["changed_on_main"] = {}
        # A worker's push updates the ref here without a fetch; when git can't tell (no branch, no commit), the change is sent.
        missing = sorted(path for path, commit in changes.items() if not self.at(self.orch).merge_base_is_ancestor(commit, f"{REMOTE}/{slug}"))
        if missing:
            t["inbox"].append(f"task changed on main ({', '.join(missing)}): fetch and implement against it")
            self.notice(f"{slug}: its task or spec changed on main; a fix worker gets the change", slug=slug)

    def check_targets(self):
        named = self.named()
        for target, info in self.run["targets"].items():
            if info["reached"]:
                continue
            task = self.list.get(target)
            if task and task["state"] == "done":
                info["reached"] = True
                self.notice(f"target {target} reached")
                continue
            if not task:
                if not info["paused"]:
                    info["paused"] = "isn't a task on main any more (removed or renamed): `sdd orchestrate targets` sets the run's targets"
                    self.notice(f"target {target} {info['paused']}", blocking=True)
                continue
            if task["state"] not in ("todo", "tech-debt", "bug") and target not in self.run["tasks"] and target not in self.run.get("forced", {}):
                outside = self.held_outside(target, task)
                if outside != info.get("outside"):
                    info["outside"] = outside
                    self.notice(f"target {target} {outside['text']}", blocking=outside["blocking"])
                continue
            info["outside"] = None
            r = self.ready(target)
            closure = sorted(r.get("closure") or [])
            # At any depth, ready or not: `candidates` lists only ready tasks, and a task two targets share under the first.
            needs = {s: [w.split(" ", 1)[1] for w in why if w.startswith("needs ")] for s, why in (r.get("stuck") or {}).items()
                     if s not in named and self.list.get(s, {}).get("state") in ("todo", "tech-debt", "bug")}
            info["needs"] = [[s, n] for s, n in sorted(needs.items()) if n] or None
            done = {s for s, t in self.list.items() if t["state"] == "done"}
            added = sorted(set(closure) - set(info["baseline"]))
            removed = sorted(set(info["baseline"]) - set(closure) - done - set(self.run["tasks"]))
            if (added, removed) != tuple(info["seen"] or ([], [])):
                info["seen"] = [added, removed]
                if added or removed:
                    self.notice(f"target {target}'s plan changed since the start: added {', '.join(added) or 'none'}; removed {', '.join(removed) or 'none'}")
            if len(added) > self.settings["replan_limit"] and not info["paused"]:
                info["paused"] = f"grew by {len(added)} tasks since the start: paused until `sdd orchestrate continue --run {self.name} {target}`"
                self.notice(f"target {target} {info['paused']}", blocking=True)

    def announce_needs(self):
        """Tells the user of each target held up by tasks skipped for their `needs`, as `check_targets` found them, once per
        set of them, with the `add` that names them. Called once the pass knows the run goes on, since `refresh` comes
        before the end check. Returns whether it told of any."""
        held = {}
        for target, info in self.run["targets"].items():
            if not info.get("needs"):
                info["needs_named"] = None
            elif not (info["paused"] or info["reached"] or info.get("outside")) and info["needs"] != info.get("needs_named"):
                held[target] = info["needs_named"] = info["needs"]
        for target, needs in held.items():
            slugs = [s for s, _ in needs]
            what = "; ".join(f"{s} needs {', '.join(n)}" for s, n in needs)
            them = "them" if len(slugs) > 1 else "it"
            how = f"`sdd orchestrate add {' '.join(slugs)} --run {self.name}` names {them}, so the run takes {them}"
            self.notice(f"target {target} is held up by tasks skipped for their needs ({what}): {how}", blocking=True)
        return bool(held)

    def held_outside(self, slug, task, ending=False, cant=None):
        """Who has a task that is in progress outside this run, and how it goes on; blocking when only the
        user can get it going again. `ending`: for the report of this run's end. `cant`: why this run couldn't take
        on what a run here left (`out_of_reach`), from a caller that checked."""
        found = self.holder(slug)
        if not found:
            # The run the lock or the claim names, said only as far as this machine can know it: a run with no state here
            # may be going in another clone.
            holder = self.lock_holder(self.owner_ref(slug))[0] or claim_run(task.get("claimed"))
            verdict, why, _ = claim_verdict(self.runs(), slug, holder)
            host_name, _, name = (holder or "").rpartition(":")
            by = (f"claimed by run {name} on {host_name}, which this machine can't check" if verdict == "unknown" else
                  f"claimed by run {name}, which has {NO_STATE}" if why == NO_STATE else
                  f"claimed by run {name} ({why})" if holder else None)
            if by:
                return {"text": f"is {task['state']}, {by}: this run leaves it to whoever has it", "blocking": False}
            claimed = f", claimed {task['claimed']}" if task.get("claimed") else ""
            return {"text": f"is {task['state']} outside any run on this machine{claimed}: this run leaves it to whoever has it", "blocking": False}
        name, state, t, going = found
        who = "this run's earlier start" if name == self.name else f"run {name}" if name else "an unnamed run"
        where = who + (f" (PR #{t['pr']})" if t.get("pr") else "")
        what = "it" if stopped_before_pr(found) else "its PR"
        if going:
            return {"text": f"belongs to {where}, which is going: this run leaves it to that one", "blocking": False}
        ended = "which ended" if state.get("finished") else "whose driver isn't running"
        if cant:
            # Whatever else it waits on: covering it, or an answer to its question, wouldn't get this run the PR.
            return {"text": f"was left in progress by {where}, {ended}: this run can't take {what} on: {cant}", "blocking": True}
        covered = self.covers(slug)
        if not covered and not state.get("finished"):
            return {"text": f"belongs to {where}, whose driver isn't running: {resume_hint(self.store.runs(), name, state)}", "blocking": True}
        # A task whose run is dead belongs to no run: the next run that covers it takes its PR on.
        q = self.waits_on(slug, found)
        when = f" once question {q} is answered" if q else ""
        cant = self.run.get("cant_take", {}).get(slug)
        if not covered:
            how = f"`sdd orchestrate start --detach {slug}` takes {what} on{when}"
        elif ending:
            # What holds the PR comes first: a restart takes it on only once that is out of the way.
            restart = f"`sdd orchestrate start --detach --run {self.name}` takes {what} on"
            how = (f"question {q} waits for your answer; once it's answered, {restart}" if q else
                   f"this run couldn't take {what} on: {cant}; once that's cleared, {restart}" if cant else restart)
        elif cant and not q:
            how = f"this run can't take {what} on: {cant}"
        else:
            how = f"this run takes {what} on{when}"
        return {"text": f"was left in progress by {where}, {ended}: {how}", "blocking": not how.startswith("this run takes")}

    @property
    def settings(self):
        return self.run["settings"]

    # --- agents ------------------------------------------------------------------------------

    def dispatch(self, slug, role, prompt, cwd, model=None, resume=None, rnd=None, carried=None, prompt_only=None, step=None,
                 cut_short=False):
        """`prompt_only` is the branch's head when the round has only findings that came in the prompt: what a
        `noop=` report is checked against. `step` is the failed step a triage looks at. `cut_short`: the usage limit ended
        the step's last agent. While that limit holds nothing starts, and the next pass finds the step again."""
        t = self.run["tasks"][slug]
        if self.usage_limit_holds():
            self.hand_back(t, {"carried": carried})
            if role == "triage":  # found again only by the step failing again, which would drop the task
                self.keep_step(t, {"role": role, "prompt": prompt, "cwd": cwd, "model": model, "round": rnd, "step": step})
            return
        session = resume or str(uuid.uuid4())
        key = f"{role}:{rnd}" if rnd is not None else role
        nth = t["attempts"].get(key, 0) + t["attempts"].get(f"unreachable:{key}", 0) + 1
        # Its own: an agent cut short would be taken for one that did its step by a report already there.
        while self.store.agent_log_size(log := self.store.agent_log_path(f"{slug}-{key.replace(':', '-')}-{nth}.jsonl")) is not None:
            nth += 1
        # Decided at every start, a step run again included, so these lines aren't part of the prompt a redo repeats.
        probe_base = self.probe_base(slug, t) if role == "review" else None
        failed = t.get("failed", {}).get(key)
        lines = (self.second_attempt(t, role, failed, cut_short) if failed or cut_short else "") + ("\nprobes=in-place" if probe_base else "")
        t["agent"] = {"role": role, "round": rnd, "key": key, "model": model, "session": session, "pid": None, "log": log, "prompt": prompt,
                      "cwd": cwd, "resume": resume, "started": self.clock(), "last_change": self.clock(), "signature": self.signature(t, log),
                      "probe_base": probe_base, "carried": carried or {}, "prompt_only": prompt_only, "step": step,
                      "cut_short": cut_short, "limit_try": bool(self.run.get("usage_limit"))}
        t.setdefault("agents", []).append({"role": role, "round": rnd, "model": model, "session": session, "resumed": bool(resume), "log": log,
                                           "started": self.clock(), "ended": None})
        # On record before the process starts: a driver dying in between finds it by its session (`recover_agents`)
        # rather than start a second one in the same worktree.
        self.save()
        t["agent"]["pid"] = self.runner.start(prompt + lines, cwd, log, model=model, session=None if resume else session, resume=resume)
        self.save()

    def second_attempt(self, t, role, failed, cut_short=False):
        """The line that tells a step's next agent why the earlier one ended and, where the step writes there, what it left in the worktree."""
        line = "\n" + " ".join([f"This is the 2nd attempt at this step: the first one {failed}."] * bool(failed) +
                               ["The agent before you on this step was cut short by the account's usage limit, not by a failure of the step."] * cut_short)
        if role not in ("worker", "fix", "final-fix"):
            return line
        base = f"{REMOTE}/{self.default_branch()}"
        wt = self.at(t["worktree"])
        commits = quietly(wt.log, "HEAD", "%h %s", exclude=(base,), default=[])
        files = quietly(wt.status_porcelain, untracked="all", default="").splitlines()
        return (f"{line} The worktree holds its work, to continue from: uncommitted files: {len(files)}, "
                f"commits since {base}: {'; '.join(commits) or 'none'}.")

    def probe_base(self, slug, t):
        """The commit a review may probe in place on: the task's worktree holds exactly the PR's head, so the probes
        test what is under review, and whatever is changed in it once the review ends is the reviewer's to undo."""
        wt = self.at(t["worktree"])
        head = wt.rev_parse("HEAD", check=False)
        status = quietly(wt.status_porcelain)
        clean = status is not None and not status.strip()
        return head if head and clean and head == wt.rev_parse(f"{REMOTE}/{slug}", check=False) else None

    def agent_ended(self, slug, t):
        if t.get("agents") and t["agents"][-1]["ended"] is None:
            t["agents"][-1]["ended"] = self.clock()
        if t["agent"] and t["agent"].get("probe_base") and self.vcs.is_dir(t["worktree"]):
            self.undo_probes(slug, t, t["agent"])
        if t["agent"] and t["agent"]["role"] in PUSHING_ROLES and self.vcs.is_dir(t["worktree"]):
            self.note_push(slug, t)
        t["agent"] = None

    def note_push(self, slug, t):
        """Records the commits made in the task's worktree that are on its pushed branch, so those past an approved one
        get a review instead of going to the user. Commit by commit: an agent's push can carry someone else's."""
        wt = self.at(t["worktree"])
        head = wt.rev_parse(f"{REMOTE}/{slug}", check=False)
        if head:
            pushed = set(wt.log(head, exclude=(f"{REMOTE}/{self.default_branch()}",))) & set(wt.commits_made())
            t["pushes"] = sorted(pushed.union(t.get("pushes") or ()))

    def undo_probes(self, slug, t, agent):
        """A reviewer restores each mutant itself, but one stopped mid-probe can't, and a mutant left behind would go
        into the next fix worker's commit: unnoticed where it survived, since the tests pass without that guard."""
        wt = self.at(t["worktree"])
        if wt.rev_parse("HEAD", check=False) != agent["probe_base"]:
            self.notice(f"{slug}: the round {agent['round']} review left {t['worktree']} on another commit than the one it reviewed "
                        f"({agent['probe_base'][:12]}), which a review never does: nothing was restored there", slug=slug)
            return
        # Untracked files stay: a mutant is an edit to a tracked file, and what a test run leaves isn't the driver's to delete.
        left = quietly(wt.status_porcelain, untracked="no", default="").splitlines()
        if left:
            quietly(wt.reset_hard)
            t["report"].append(f"note=the round {agent['round']} review left {len(left)} changed file(s) in the worktree: restored")

    def signature(self, t, log):
        parts = [str(self.store.agent_log_size(log) or 0)]
        if self.vcs.is_dir(t["worktree"]):
            wt = self.at(t["worktree"])
            parts.append(wt.rev_parse("HEAD", check=False) or "")
            parts.append(quietly(wt.status_porcelain, default=""))
        return hashlib.sha1("\0".join(parts).encode()).hexdigest()

    def stalled(self, t, agent):
        """Why a live agent is taken as stalled, or None while it isn't."""
        now, sig = self.clock(), self.signature(t, agent["log"])
        if sig != agent["signature"]:
            agent["signature"], agent["last_change"] = sig, now
        elif self.runner.busy(agent["pid"]):
            agent["last_busy"] = now
            if now - agent["last_change"] > BUSY_STALL_SECONDS:
                return f"no change in its worktree or output for {BUSY_STALL_SECONDS // 3600} hours, with a command it started still running"
        elif now - max(agent["last_change"], agent.get("last_busy", 0)) > STALL_SECONDS:
            return f"no change in its worktree or output, and no command running, for {STALL_SECONDS // 60} minutes"
        return None

    def reap(self, slug, t):
        agent = t["agent"]
        if not agent:
            return
        if self.run.get("stopping_now"):
            self.agent_ended(slug, t)
            self.hand_back(t, agent)
            t["report"].append(f"stopped={agent['role']} stopped with the run")
            return
        if self.runner.alive(agent["pid"]):
            why = self.stalled(t, agent)
            if why:
                self.runner.stop(agent["pid"])
                self.agent_ended(slug, t)
                self.usage_limit_over(agent)
                self.failed_attempt(slug, t, agent, f"stalled: {why}")
            return
        self.agent_ended(slug, t)
        report = parse_report(self.runner.result(agent["log"]))
        limit = self.runner.usage_limit(agent["log"])
        if limit:
            self.hit_usage_limit(agent, limit)
            if not did_its_step(agent["role"], report):
                self.keep_step(t, {**agent, "cut_short": True})
                return
        else:
            self.usage_limit_over(agent)
        keys = {k for k, _ in report}
        if not keys & set(FIRST_KEY[agent["role"]]):
            self.failed_attempt(slug, t, agent, "ended without a usable report")
            return
        if not did_its_step(agent["role"], report):
            stopped = first(report, "stopped") or ""
            why = first(report, "unreachable") or (stopped if NETWORK_RE.search(stopped) else None)
            if why:
                self.agent_unreachable(slug, t, agent, why)
                return
        t.get("failed", {}).pop(agent["key"], None)  # a later step with the same key (a judge's, next round) is no second attempt
        getattr(self, "handle_" + agent["role"].replace("-", "_"))(slug, t, agent, report)

    def agent_unreachable(self, slug, t, agent, why):
        """An agent stopped because the remote or the host was out of reach: the same step, with the same prompt,
        runs again once a fetch gets through, without counting as a failed attempt."""
        key = f"unreachable:{agent['key']}"
        t["attempts"][key] = t["attempts"].get(key, 0) + 1
        if t["attempts"][key] > UNREACHABLE_REDOS:
            self.failed_attempt(slug, t, agent, f"stopped on the network {UNREACHABLE_REDOS} times, last: {why}")
            return
        self.keep_step(t, agent)
        self.notice(f"{slug}: the {agent['role']} agent couldn't reach the remote ({why}): it runs again once the remote is back", slug=slug)
        self.unreachable(Unreachable([agent["role"]], why))
        self.last_refresh = None  # the next pass fetches, and so finds out whether it is back

    def hit_usage_limit(self, agent, limit):
        """The account's usage limit ended an agent: it would end any other, so the run starts none until a try gets through
        (`usage_limit_holds`). It says nothing of the task, whose step runs again."""
        now, held = self.clock(), self.run.get("usage_limit") or {"since": self.clock(), "told": False, "tried": 0}
        tried, reset = max(held["tried"], agent["started"]), limit["resets_at"]
        trying = agent.get("limit_try")
        # A reset the last try started after is past, and the limit still there: it is late. The hour is from the try, not from
        # when its log is read: the driver may have been down in between.
        try_at = min((agent["started"] if trying else now) + USAGE_LIMIT_RETRY_SECONDS, reset if reset and reset > tried else float("inf"))
        if not trying:  # one that was running when the wait began says nothing against the time set for the next try
            try_at = min(try_at, held.get("try_at", try_at))
        self.run["usage_limit"] = {**held, "message": limit["message"], "tried": tried, "try_at": try_at}

    def usage_limit_holds(self):
        """Whether no agent may start: until the time of the next try, and then while the one agent that tries runs."""
        limit = self.run.get("usage_limit")
        return bool(limit) and (self.clock() < limit["try_at"] or self.trying_usage_limit() is not None)

    def trying_usage_limit(self):
        return next((slug for slug, t in self.tasks() if t["agent"] and t["agent"].get("limit_try")), None)

    def usage_limit_over(self, agent):
        """The end of `agent` by anything but the limit ends the wait, when it was the one trying it."""
        limit = self.run.get("usage_limit")
        if limit and agent.get("limit_try"):
            self.run["usage_limit"] = None
            self.notice(f"the usage limit is over after {duration(self.clock() - limit['since'])}: the run goes on")

    def tell_usage_limit(self):
        """One ping a wait, once every agent that ended was read, so it names all the tasks that wait."""
        limit = self.run.get("usage_limit")
        if not limit or limit["told"] or self.stopping():
            return
        limit["told"] = True
        waiting = [slug for slug, t in self.tasks(active=True) if not t["agent"] and not t["queued"]]
        running = [slug for slug, t in self.tasks() if t["agent"]]
        when = "now" if limit["try_at"] <= self.clock() else f"at {local_time(limit['try_at'])}"
        self.notice(f"the agents' account is at its usage limit ({limit['message']}): the run starts no agent, tries one again {when} and goes on by "
                    "itself once the limit is over" + (f"; waiting: {', '.join(waiting)}" if waiting else "")
                    + (f"; still running: {', '.join(running)}" if running else ""), blocking=True)

    @staticmethod
    def keep_step(t, agent):
        """Keeps an agent's step for `advance` to run again. A triage's apart: the task may have a step of its own waiting."""
        t["redo_triage" if agent["role"] == "triage" else "redo"] = redo_of(agent)

    @staticmethod
    def hand_back(t, agent):
        """Puts back the lines `carry` took for an agent that didn't do its step, so the next attempt gets them too."""
        for k, lines in (agent.get("carried") or {}).items():
            t[k] = lines + (t.get(k) or [])

    def failed_attempt(self, slug, t, agent, why):
        self.hand_back(t, agent)
        key = agent["key"]
        t["attempts"][key] = t["attempts"].get(key, 0) + 1
        self.notice(f"{slug}: the {agent['role']} agent {why}", slug=slug)
        if agent["role"] == "triage":
            if not self.hold_if_landed(slug, t):
                self.drop(slug, f"triage {why}")
        elif t["attempts"][key] >= ATTEMPTS:
            self.drop(slug, f"the {agent['role']} agent {why}, twice")
        else:
            t.setdefault("failed", {})[key] = why

    def keep_for_report(self, t, report):
        t["report"] += [f"{k}={v}" for k, v in report if k in ("rejected", "proposed", "failed", "note", "escalated", "resumed")]

    def handle_worker(self, slug, t, agent, report):
        self.keep_for_report(t, report)
        taken = first(report, "taken")
        if taken is not None and not first(report, "pr"):
            self.finalize(slug, "taken", f"claimed by another run or session: {taken}")
            self.notice(f"{slug}: claimed by another run or session first", slug=slug)
            return
        stopped = first(report, "stopped")
        if stopped and not first(report, "pr"):
            self.drop(slug, f"worker stopped: {stopped}")
            return
        number = pr_number(first(report, "pr"))
        if number is None:
            self.drop(slug, f"the worker's report names no PR number: pr={first(report, 'pr') or ''}")
            return
        t["pr"] = number
        t["checks"] = first(report, "checks")
        t["session"] = agent["session"]
        self.after_work(slug, t, report)

    def after_work(self, slug, t, report):
        for new in values(report, "split"):
            if self.run["allowed"] is not None:
                self.run["allowed"].append(new)
            self.notice(f"{slug}: split, the rest is task {new}", slug=slug)
        for url in values(report, "planning"):
            number = re.search(r"(\d+)\D*$", url)
            outcome = "not merged: no PR number"
            if number:
                try:
                    self.hosted("pr-merge", number.group(1))
                    outcome = "handed to the host to merge"
                except Error as e:
                    outcome = f"not merged: {last_line(e)}"
            self.notice(f"{slug}: planning PR {url} {outcome}", slug=slug)
        held = first(report, "held")
        if held and self.blocks_task(slug, t, held):
            self.hold(slug, t, held)
        elif held:
            # Only an answer to a question that blocks the task resumes a held PR, so a hold on anything else would
            # strand it; a question that blocks another task rides in the PR to main, where it holds that task.
            t["report"].append(f"not_held={held}: the agent reported a hold that names no open question blocking {slug}")
            self.notice(f"{slug}: reported held={held}, which names no open question blocking it: PR #{t['pr']} goes on", slug=slug)

    def blocks_task(self, slug, t, q):
        """Whether `q` is an open question that blocks the task, on the PR branch (just asked there) or on main."""
        branch = []
        with contextlib.suppress(Error):
            branch = plain(ops.questions(Project.open(self.at(t["worktree"])), include_all=True))
        return any(x["slug"] == q and x["state"] == "open" and slug in x["blocks"] for x in [*branch, *self.questions.values()])

    def handle_review(self, slug, t, agent, report):
        if first(report, "stopped") and not first(report, "review"):
            self.failed_attempt(slug, t, agent, f"stopped: {first(report, 'stopped')}")
            return
        t["report"] += [f"note={v}" for v in values(report, "note")]
        t["for_fix"] += [f"hold={v}" for v in values(report, "hold")]
        for line in values(report, "other_task"):
            other = line.split(":", 1)[0].strip()
            target = self.run["tasks"].get(other)
            if target and not target["final"]:
                target["inbox"].append(f"from {slug}'s review (comment {first(report, 'review')}): {line}")
            else:
                t["report"].append(f"other_task={line}")

    def handle_fix(self, slug, t, agent, report):
        self.keep_for_report(t, report)
        if first(report, "stopped") and not first(report, "checks"):
            self.failed_attempt(slug, t, agent, f"stopped: {first(report, 'stopped')}")
            return
        noop = first(report, "noop")
        if noop is not None:
            refused = self.noop_refused(slug, t, agent)
            if refused:
                self.failed_attempt(slug, t, agent, f"reported noop={noop}, but {refused}")
                return
            # What the round carried is done with: the agent decided it needs no change.
            t["report"].append(f"noop={noop}")
            self.notice(f"{slug}: the fix agent found the findings in its prompt need no change: {noop}", slug=slug)
            return
        t["checks"] = first(report, "checks")
        t["session"] = agent["session"]
        t["disputed"] = values(report, "disputed")
        self.after_work(slug, t, report)

    def noop_refused(self, slug, t, agent):
        """Why a fix agent's `noop=` doesn't end its round, or None when it does."""
        start = agent.get("prompt_only")
        if not start:
            return "the round wasn't one of findings that came in the prompt alone"
        carried = (agent.get("carried") or {}).get("for_fix", [])
        # A hold must hold the PR, and a judge decided its finding needs a fix.
        if any(line.startswith("hold=") or (line.startswith("decision=") and re.search(r":\s*fix\s*:", line)) for line in carried):
            return "the round carried a hold or a judge's fix decision"
        heads = {self.at(t["worktree"]).rev_parse(ref, check=False) or "" for ref in ("HEAD", f"{REMOTE}/{slug}")}
        if heads != {start}:
            return f"the branch's head moved from {start[:12]}"
        return None

    handle_final_fix = handle_fix

    def handle_judge(self, slug, t, agent, report):
        review = t.get("disputed_review")
        # Reviews number their findings alike, and the next agent may have a newer one to answer.
        decisions = [d + (f" (on review comment {review})" if review else "") for d in values(report, "decision")]
        t["for_review"] += [f"decision={d}" for d in decisions]
        t["for_fix"] += [f"decision={d}" for d in decisions if re.search(r":\s*fix\s*:", d)]
        t["disputed"] = []

    def handle_triage(self, slug, t, agent, report):
        if self.hold_if_landed(slug, t):
            return
        if first(report, "drop") is not None:
            self.drop(slug, f"triage: {first(report, 'drop')}")
        elif first(report, "user") is not None:
            self.hand_to_user(slug, f"triage: {first(report, 'user')}")

    # --- moving a task on --------------------------------------------------------------------

    def advance(self, slug, t):
        # An agent still on the record has a report to reap first: one taken on with its PR (`unapplied`).
        if t["held"] or t["agent"]:
            return
        if t.get("redo_triage"):  # ahead of the step that failed, a merge included
            self.run_again(slug, t, "redo_triage")
            return
        if t["queued"]:
            return
        if t.get("holding"):
            self.hold(slug, t, t["holding"])
            return
        if t["pr"] and not t.get("owner_ref"):
            # From its PR on, the task's lock keeps another run from taking the PR on while this one works on it.
            if "owner_tried" in t and t["owner_tried"] == self.last_refresh:
                return
            taken = self.take_owner(slug, f"PR #{t['pr']}")
            if taken is None:
                return
            if not taken:
                # Not a gone run of this machine's (`take_owner` takes their locks over): a run on another machine may be
                # working on the PR, or be gone there; only the user can tell, so the task waits for them, trying again at each refresh.
                t["owner_tried"] = self.last_refresh
                if not t.get("owner_blocked"):
                    t["owner_blocked"] = True
                    holder = self.holders.get(slug)
                    ref = self.owner_ref(slug)
                    self.notice(f"{slug}: {holder or 'another run'} holds the lock of PR #{t['pr']}, so this run waits; "
                                f"if that run is gone, `git push {REMOTE} :{ref}` frees it", slug=slug, blocking=True)
                return
            t["owner_ref"] = self.owner_ref(slug)
            t.pop("owner_tried", None)
            t.pop("owner_blocked", None)
        if t.get("redo") and self.run_again(slug, t):
            return
        cwd = t["worktree"]
        if not t["pr"]:
            claimed = " The task is already claimed by this run: don't claim it again." if t["seen_in_progress"] else ""
            light = self.list.get(slug, {}).get("worker") == "light"
            model = self.model("light" if light else "default")
            resume = "".join(f"\n{line}" for line in t.get("resume") or [])
            self.dispatch(slug, "worker", f"Follow {self.docs}/role-worker.md. Task {slug}, worktree {cwd}.{claimed}{resume}", cwd, model=model)
            return
        self.forward_changes(slug, t)
        r = self.next_round(slug, t)
        reviews, decisions = r.get("reviews", "").split(), r.get("decisions", "").split()
        if t["disputed"]:
            self.dispatch(slug, "judge", self.judge_prompt(slug, t, t.get("disputed_review") or (reviews[-1] if reviews else "?"),
                                                           decisions[-1] if decisions else "?"), cwd, model=self.model("default"))
            return
        # The review a fix of this pass answers, and so disputes: the user may post another before the judge decides (`rework`).
        t["disputed_review"] = reviews[-1] if reviews else None
        nxt = r["next"]
        # A review no fix answered yet takes what came in with its own fix, so neither is left aside; nothing that still
        # waits to be applied (a hold, a judge's fix) lets the PR be approved.
        if (t["inbox"] and nxt not in ("fix", "final-fix")) or (t["for_fix"] and nxt == "approve"):
            carried = self.carry(t, "inbox", "for_fix", "drop_reason", "kept_work")
            lines = carried["inbox"] + carried["for_fix"] + self.drop_lines(carried)
            if not r.get("reviews"):
                lines.append("The PR has no review yet: post no decisions comment, the first review covers this fix.")
            prompt = (f"Follow {self.docs}/role-fix.md (\"A finding that comes in the prompt\"). Task {slug}, worktree {cwd}, PR {t['pr']}, "
                      f"round: {r['round']}, reviews: {r.get('reviews', '')}" + (f", decisions: {r['decisions']}" if r.get("decisions") else "") +
                      ".\n" + "\n".join(lines))
            head = self.at(cwd).rev_parse(f"{REMOTE}/{slug}", check=False)
            self.dispatch(slug, "fix", prompt, cwd, model=self.model(r.get("model", "default")), rnd=r["round"], carried=carried,
                          prompt_only=head or None)
            return
        extra, carried = "", {}
        if nxt in ("fix", "final-fix"):
            carried = self.carry(t, "inbox", "for_fix", "drop_reason", "kept_work")
            extra = "".join(f"\n{line}" for line in carried["for_fix"] + self.drop_lines(carried))
            if r.get("decisions") and any(line.startswith("decision=") for line in carried["for_fix"]):
                extra = f"\ndecisions: {r['decisions']}" + extra
            if carried["inbox"]:
                extra += f"\n{PROMPT_FINDINGS}\n" + "\n".join(carried["inbox"])
        if nxt == "review":
            role = ROLE_FILE["review" if r["round"] == 1 else "rereview"]
            prompt = f"Follow {self.docs}/{role}. Task {slug}, PR {t['pr']}, round: {r['round']}, checks: {t['checks'] or 'unknown'}"
            prompt += "".join(f", {k}: {r[k]}" for k in ("reviews", "decisions", "range") if r.get(k)) + "."
            carried = self.carry(t, "for_review")
            prompt += "".join(f"\n{line}" for line in carried["for_review"])
            self.dispatch(slug, "review", prompt, cwd, model=self.model(r.get("model", "default")), rnd=r["round"], carried=carried)
        elif nxt == "fix":
            prompt = f"Follow {self.docs}/role-fix.md. Task {slug}, worktree {cwd}, PR {t['pr']}, round: {r['round']}, reviews: {r.get('reviews', '')}"
            prompt += (f", escalate: {r['escalate']}" if r.get("escalate") else "") + "." + extra
            self.dispatch(slug, "fix", prompt, cwd, model=self.model(r.get("model", "default")), rnd=r["round"], carried=carried)
        elif nxt == "final-fix":
            message = f"Final fix: follow {self.docs}/role-fix.md, \"The final fix\". PR {t['pr']}, round: {r['round']}, reviews: {r.get('reviews', '')}.{extra}"
            if t["session"] and not t["attempts"].get(f"final-fix:{r['round']}"):
                self.dispatch(slug, "final-fix", message, cwd, resume=t["session"], rnd=r["round"], carried=carried)
            else:
                prompt = f"Follow {self.docs}/role-fix.md. Task {slug}, worktree {cwd}, PR {t['pr']}, round: {r['round']}, reviews: {r.get('reviews', '')}.\n{message}"
                self.dispatch(slug, "final-fix", prompt, cwd, model=self.model("default"), rnd=r["round"], carried=carried)
        elif nxt == "approve":
            self.approve(slug, t, r)
        elif nxt == "stop":
            self.hand_to_user(slug, f"{r['round']} rounds with findings still open")

    @staticmethod
    def in_triage(t):
        """Whether a triage looks at the task's failed step, or waits to: the step doesn't run meanwhile."""
        return bool(t.get("redo_triage")) or (t["agent"] or {}).get("role") == "triage"

    def run_again(self, slug, t, kept="redo"):
        """Starts the step `t[kept]` is of, unless the usage limit holds. False when the PR shows that step done (its agent was
        cut short after posting its comment) or overtaken: the task then goes on from its PR."""
        redo = t[kept]
        if self.usage_limit_holds():
            return True
        if redo.get("cut_short") and redo["round"] is not None and not redo["prompt_only"]:
            r = self.next_round(slug, t)
            if (r["next"], r["round"]) != (redo["role"], redo["round"]):
                self.hand_back(t, t.pop(kept))
                return False
        del t[kept]
        self.dispatch(slug, redo["role"], redo["prompt"], redo["cwd"], model=redo["model"], resume=redo["resume"], rnd=redo["round"],
                      carried=redo.get("carried"), prompt_only=redo.get("prompt_only"), step=redo.get("step"), cut_short=bool(redo.get("cut_short")))
        return True

    def next_round(self, slug, t):
        """What `sdd round` says of the task's PR."""
        # What came in the prompt is fixed first, in the round it came in, and that fix's review covers what was pushed too.
        pushes = None if t["inbox"] or t["for_fix"] else t.get("pushes")
        return plain(self.call(["sdd", "round", slug, "--pr", str(t["pr"])], ops.review_round, self.data().files, self.at(self.orch), self.host,
                               slug, pr=int(t["pr"]), pushes=pushes))

    def step_of(self, slug, t):
        """The step a task with no agent is on, as `advance` would go on with it: worker, review, fix or merge; None when the
        host can't tell. It is for the reader: whoever takes the task on finds its step again from the PR."""
        if not t["pr"]:
            return "worker"
        if t["queued"] or t.get("merging"):
            return "merge"
        if t["inbox"] or t["disputed"]:
            return "fix"
        r = None if self.run.get("unreachable") else quietly(self.next_round, slug, t, failing=Error)
        if not r:
            return None
        return "review" if r["next"] == "review" else "merge" if r["next"] == "approve" and not t["for_fix"] else "fix"

    @staticmethod
    def carry(t, *keys):
        """Takes the task's lines under `keys` for one agent's prompt; `failed_attempt` hands them back."""
        carried = {k: t.get(k) or [] for k in keys}
        for k in keys:
            t[k] = []
        return carried

    @staticmethod
    def drop_lines(carried):
        """Why the PR was dropped, and where a stopped run's unfinished work is, for a fix that runs anyway. Never in the inbox:
        there it would start a fix of its own, and send a final fix small enough to land to a re-review."""
        dropped = [f"an earlier attempt at this PR was dropped: {why}: settle what caused it if it still holds" for why in carried["drop_reason"]]
        return dropped + [f"{kept}: take from it what still holds. It was never checked, and may hold what mustn't leave the machine: "
                          "leave that out of what you push" for kept in carried["kept_work"]]

    def model(self, name):
        return self.settings["models"].get(name, self.settings["models"].get("default"))

    def judge_prompt(self, slug, t, review, decisions):
        return (f"You decide the disputed findings of an orchestrated run's PR {t['pr']} (task {slug}). Read the review they are of (comment {review}) and "
                f"the worker's decisions (comment {decisions}) with `sdd host comment-get {t['pr']} <id>`, and the task "
                f"with `sdd brief {slug}`. The worker rejected these findings again after the re-review re-raised them:\n" + "\n".join(t["disputed"]) +
                "\nFor each, decide whether it stands (the next fix worker applies it) or is dropped (the next re-review doesn't raise it again), "
                "by whether the finding or the reason holds, never by which costs less. A rejection as out of scope of a real problem holds only "
                "when the decision names a task that records it (`sdd show <slug>` finds it): without one, decide fix, with recording that task "
                "as the fix. Change nothing. Reply with only one line per finding: "
                "decision=<finding>: fix|drop: <reason in one line>")

    def triage_prompt(self, slug, step, cmd, log):
        return (f"A step of an orchestrated run failed and the driver can't tell why. Task {slug}, step {step}, command `{' '.join(cmd)}`; "
                f"its output is in {log}. Look at the repository's state if you need to, change nothing, and reply with only one line: "
                "retry=<why it is transient> (running the step again will work), drop=<reason> (the task can't go on in this run), or "
                "user=<what the user must do or decide>.")

    def approve(self, slug, t, r):
        if r.get("unreviewed"):
            line = f"final_fix=round {r['round']}, review comment {r['reviews'].split()[-1]}, commits {r['unreviewed']}: landed without a re-review"
            if line not in t["report"]:
                t["report"].append(line)
        if not t["approved"]:
            quietly(self.hosted, "pr-ready", t["pr"], failing=Error)
            if self.settings["approve"]:
                try:
                    self.hosted("pr-approve", t["pr"])
                except Error as e:
                    t["report"].append(f"failed=approve: {last_line(e)}")
            t["approved"] = True
        t["approved_head"] = r.get("commit")
        risk = t["risk"] = r.get("risk")
        review_areas = self.settings.get("review_areas") or []
        # The plan's marker, not a run setting: no merge policy or run flag drops it (rule: 2026-12-09-user-review-only-where-needed).
        marked = self.list.get(slug, {}).get("user_review")
        asked = [f"you review this task: {marked}"] if marked else []
        if not risk_allowed(self.settings["merge"], risk):
            self.hand_to_user(slug, "; ".join([f"approved; risk {risk or 'unrated'} is above merge={self.settings['merge']}", *asked]))
            return
        if asked:
            self.hand_to_user(slug, f"approved; {asked[0]}")
            return
        # A PR's areas are its task's and the ones its reviews say the diff touches; a review that names none leaves it unknown.
        mine = user_reviews(self.list.get(slug, {}).get("areas", []) + r.get("areas", []), review_areas)
        if mine:
            self.hand_to_user(slug, f"approved; touches {mine[0]}, which you review ({mine[1]})")
        elif review_areas and "areas" not in r:
            self.hand_to_user(slug, f"approved; the review named no areas, and you review {' '.join(review_areas)}")
        else:
            t["queued"] = True

    # --- merging -----------------------------------------------------------------------------

    def request_merge(self, slug, t):
        """Asks the host to merge the approved head. What has to pass first, the merge method and
        whether PRs land at once or through a queue are the repo's (hosting.md); the driver reads
        what came of it from the PR's state."""
        # From the orchestrator's worktree: a driver that died right after a merge left the task's removed already.
        self.fetch(self.orch)
        orch = self.at(self.orch)
        head = orch.rev_parse(f"{REMOTE}/{slug}")
        approved = t.get("approved_head")
        if approved and orch.rev_parse(f"{approved}^{{commit}}", check=False) != head:
            self.moved_past_approved(slug, t, approved, head)
            return
        try:
            self.hosted("pr-merge", t["pr"], head)
        except errors.Unreachable:
            raise
        except Error as e:
            state = self.hosted("pr-state", t["pr"]).strip()
            if state.split()[:1] == ["merged"]:
                self.merged(slug, t)  # by a driver that died before saving it, or by hand
            elif state.split()[:1] in (["conflict"], ["behind"], ["failed"]):
                self.merge_returned(slug, t, state)
            else:
                self.hand_to_user(slug, f"the host refused the merge: {last_line(e)}")
            return
        t["merging"] = head
        self.check_merge(slug, t)

    def check_merge(self, slug, t):
        state = self.hosted("pr-state", t["pr"]).strip()
        kind = state.split()[0] if state else ""
        if kind == "merged":
            self.merged(slug, t)
        elif kind == "closed":
            self.hand_to_user(slug, f"PR #{t['pr']} was closed without merging")
        elif kind in ("conflict", "behind", "failed"):
            self.merge_returned(slug, t, state)
        elif kind not in ("open", "waiting"):
            raise Failure(["sdd", "host", "pr-state", str(t["pr"])], f"not a PR state: {state or 'no output'}")
        else:
            # A host that waits keeps the merge it was asked for when the branch moves, and lands the new head.
            heads = self.at(self.orch).ls_remote(REMOTE, f"refs/heads/{slug}", retry=False)
            if heads and heads[0][0] != t["merging"]:
                self.moved_past_approved(slug, t, t["merging"], heads[0][0])

    def cancel_merge(self, pr):
        try:
            self.hosted("pr-cancel-merge", pr)
        except errors.Unreachable:
            raise
        except Error:
            pass  # there may be none waiting

    def withdraw_merge(self, pr):
        """Withdraws the merge the host may be waiting on for a task the run stops watching. While the host is out of
        reach it stays in the run, which tries again each pass and doesn't end before it gets through."""
        pending = self.run.setdefault("withdrawals", [])
        try:
            self.cancel_merge(pr)
            merged = pr in pending and self.pr_merged({"pr": pr})  # the host may have landed it during the outage
        except errors.Unreachable as e:
            self.unreachable(e)
            if pr not in pending:
                pending.append(pr)
                self.notice(f"PR #{pr}: its merge couldn't be withdrawn yet, so a commit pushed to it could still land; "
                            "the run tries again", blocking=True)
            return
        if pr in pending:
            pending.remove(pr)
            self.notice(f"PR #{pr}: it merged before its merge could be withdrawn: check what landed" if merged
                        else f"PR #{pr}: its merge is withdrawn", blocking=merged)

    def moved_past_approved(self, slug, t, approved, head):
        """The host merges the head it has, so a commit pushed past the reviewed or decided one would land unseen:
        handing the task over withdraws the merge."""
        self.hand_to_user(slug, f"the branch moved past the approved commit {approved[:12]} to {head[:12]}: no review covers the rest")

    def pr_merged(self, t):
        if not t["pr"]:
            return False
        try:
            return self.hosted("pr-state", t["pr"]).split()[:1] == ["merged"]
        except errors.Unreachable:
            raise
        except Error:
            return False

    def merge_returned(self, slug, t, state):
        """The host can't land the PR as it is: the next fix worker makes it landable, and a review follows."""
        self.cancel_merge(t["pr"])  # a fix pushed meanwhile mustn't land unreviewed; asked, maybe, by a driver that died before saving it
        t["merging"], t["queued"] = None, False
        t["merge_returns"] = t.get("merge_returns", 0) + 1
        if t["merge_returns"] > MERGE_RETURN_CAP:
            self.hand_to_user(slug, f"the host turned the merge back {t['merge_returns']} times, last: {state}")
            return
        kind, _, detail = state.partition(" ")
        main = f"{REMOTE}/{self.default_branch()}"
        if kind == "conflict":
            files = self.conflicting_files(slug)
            t["inbox"].append(f"merge {main} into the branch: it conflicts in {', '.join(files) or 'some files'}")
        elif kind == "behind":
            t["inbox"].append(f"merge {main} into the branch: the repo lands only branches up to date with it")
        else:
            t["inbox"].append(f"a check the repo requires failed ({detail or 'unnamed'}): read its output on the PR and fix the cause")
        self.notice(f"{slug}: the host turned the merge of PR #{t['pr']} back ({state}); a fix worker takes it", slug=slug)

    def conflicting_files(self, slug):
        self.fetch(self.orch)
        return self.at(self.orch).merge_tree(f"{REMOTE}/{self.default_branch()}", f"{REMOTE}/{slug}")[1]

    def merged(self, slug, t):
        if self.data_rel() is None:
            proj = self.project()
            self.call(["sdd", "done", slug, "--merge"], ops.done, proj, self.at(self.orch), self.host_at(proj.repo.path), slug, merge=True)
        self.finish_merged(slug, t)

    def finish_merged(self, slug, t):
        """Lets go of a task whose PR is merged and which main has, or is about to have, as done."""
        self.finalize(slug, "merged", f"PR #{t['pr']} merged at risk {t.get('risk')}")
        self.run["picked_merged"] = self.run.get("picked_merged", 0) + 1
        self.last_refresh = None  # dependents may be ready now

    def follow_left_pr(self, slug, t):
        """What the user did with a PR the run left to them, which stays out of the run's hands: main having the task done
        says they merged it, with no host call, even one they closed first; whether they closed it is asked of the host,
        every USER_PR_CHECK_SECONDS."""
        final = t["final"]
        if self.list.get(slug, {}).get("state") == "done":
            self.merged_by_user(slug, t)
            return
        now = self.clock()
        if final["state"] != "user" or now - final.get("checked", final["at"]) < USER_PR_CHECK_SECONDS:
            return
        final["checked"] = now
        state = quietly(self.hosted, "pr-state", t["pr"], default="", failing=Error).split()[:1]
        if state == ["merged"]:  # main doesn't have it done yet, or has its task data elsewhere
            self.merged_by_user(slug, t)
        elif state == ["closed"]:
            final.update(state="closed", reason=f"by you (PR #{t['pr']})", left=final["reason"])

    def merged_by_user(self, slug, t):
        """Records the merge as one the run made would be, keeping when the run let the task go, and cleans up as `finalize`
        would have: the branch once its worktree is gone, unless that worktree has changes nobody committed."""
        final = t["final"]
        t["final"] = {"state": "merged", "by": "user", "reason": f"by you (PR #{t['pr']})", "left": final.get("left", final["reason"]), "at": final["at"]}
        t["dropped_on"] = None
        if self.vcs.is_dir(t["worktree"]):
            try:
                self.vcs.worktree_remove(t["worktree"], force=False)
            except VcsError:
                return
        self.vcs.branch_delete(slug)

    # --- ending a task -----------------------------------------------------------------------

    def hold(self, slug, t, q):
        """The PR waits on a question only the user answers: the question goes to main so the
        decisions band shows it, and the slot is freed."""
        t["holding"] = q  # until it is held: a step that fails on the way runs the hold again, never the PR on without it
        rel = self.data_rel()
        if rel is not None:
            self.ship_question(slug, t, q, rel)
        t["holding"] = None
        t["held"], t["held_since"] = q, self.clock()
        # Nobody works on the PR while it's held: whichever run takes it on once it's answered takes the lock.
        self.release_owner(t)
        self.notice(f"{slug}: PR #{t['pr']} is held on question {q}; answer it to let the run go on", slug=slug, blocking=True)

    def ship_question(self, slug, t, q, rel):
        """Puts the PR's question on main, unless it is there."""
        path = os.path.join(rel, "questions", "open", f"{q}.md")
        src, dst = os.path.join(t["worktree"], path), os.path.join(self.orch, path)
        orch = self.at(self.orch)
        if not orch.exists(src) or self.question_landed(t, q, rel):
            return
        branch = f"ship/hold-{slug}-{q}"
        # What an earlier try left would refuse this one's push; a driver that died in it kept no record of the try.
        quietly(orch.delete_remote_branch, REMOTE, branch)
        # An earlier hold's copy stays until the next refresh, and would go out again, answered on main since or not.
        orch.reset_hard()
        # `sdd ship` takes every change under the data root, which may be the whole worktree, where an agent may have run.
        orch.clean(rel or ".")
        orch.copy_file(src, dst)
        try:
            proj = self.project()
            self.call(["sdd", "ship", "--branch", branch, "--merge"], ops.ship, proj, orch, self.host_at(proj.repo.path),
                      f"Hold {slug}: {self.question_title(src) or q}", f"PR #{t['pr']} ({slug}) waits on this question.",
                      branch=branch, merge=True)
        except Failure:
            # The copy would go out with another task's question, or outlive its answer on main.
            orch.reset_hard()
            orch.clean(os.path.join(rel, "questions"))
            self.fetch(self.orch)
            if not self.question_landed(t, q, rel):
                raise
            self.last_refresh = None  # only a step after the merge failed: the question is on main, and the next pass reads it

    def question_landed(self, t, q, rel):
        """Whether the main last fetched has the question as the PR asks it, or answered already."""
        orch, main = self.at(self.orch), f"{REMOTE}/{self.default_branch()}"
        try:
            on_main = orch.read_file(os.path.join(rel, "questions/open", f"{q}.md"), rev=main)
        except FileNotFoundError:
            return orch.cat_file_exists(f"{main}:{os.path.join(rel, 'questions/answered', f'{q}.md')}")
        src = os.path.join(t["worktree"], rel, "questions", "open", f"{q}.md")
        return not orch.exists(src) or orch.read_file(src) == on_main

    def hold_if_landed(self, slug, t):
        """Holds a task whose hold failed on the way when its question reached main after all, whatever triage made of the
        failure. Returns whether it did."""
        q = t.get("holding")
        rel = self.data_rel() if q else None
        if rel is None:
            return False
        self.fetch(self.orch)
        if not self.question_landed(t, q, rel):
            return False
        self.hold(slug, t, q)
        self.last_refresh = None
        return True

    def question_title(self, path):
        m = re.search(r'^title:\s*"?(.*?)"?\s*$', self.vcs.read_file(path), re.M)
        return m.group(1) if m else None

    # Both leave the task claimed on main, often with an open PR, until the user decides: so both ping.
    def hand_to_user(self, slug, reason):
        self.finalize(slug, "user", reason)
        self.notice(f"{slug}: left to you: {reason}", slug=slug, blocking=True)

    def drop(self, slug, reason):
        self.finalize(slug, "dropped", reason, keep_worktree=True)
        t = self.run["tasks"][slug]
        snap = t["dropped_on"] or {}
        claimed = snap.get("claimed")
        again = self.retake_line(slug, t) if claimed is False and snap["after"] is not None else None  # None: not a task on main
        pr = t["pr"] or (self.open_pr(slug) if claimed else None)
        unmerged = self.keep_work(slug, t, reason, pr)
        left = f"; its worktree {t['worktree']} is kept, with unmerged paths left uncommitted: {', '.join(unmerged)}" if unmerged else ""
        kept = t.get("kept")
        if pr and claimed is not False:
            # Not a release: the fresh start it leads to wants the PR closed, and its reviews and work are lost.
            hint = (f"; once what stopped it is settled, `sdd orchestrate rework {slug} -m \"<finding>\"` sends PR #{pr} back with what to fix, "
                    f"or `sdd orchestrate add {slug} --run {self.name}` takes it on as it stands while this run is going")
        else:
            shows = f"`sdd orchestrate add {slug} --run {self.name}` shows what taking it back would do; "
            if kept:
                hint = f"; {self.kept_line(slug, kept)}; " + (
                    f"{shows}`sdd release {slug}` re-plans it, and the retake resumes from the branch: this run's when it is ready, if it "
                    "is still going, or a new run's" if claimed else
                    f"{again}, resuming from the branch" if again else "a run that takes it again resumes from the branch")
            else:
                hint = (f"; {shows}once it is re-planned, `sdd release {slug}`: this run takes it again when it is ready, if it is still "
                        "going, or a new run does" if claimed else f"; {again}" if again else "")
        self.notice(f"{slug}: dropped: {reason}{left}{hint}", slug=slug, blocking=True)

    def open_pr(self, slug):
        """The task's open PR, for one whose worker never reported it; None without exactly one."""
        prs = quietly(self.pr_find, slug, default=[], failing=Error)
        return int(prs[0]) if len(prs) == 1 else None

    def may_have_pr(self, slug):
        """Whether the task's branch has an open PR, or the host can't say: a PR its worker never reported, at a drop or a
        stop. Unsure, it counts as one: a drop doesn't push the branch, and a stop pushes its commits without the WIP one."""
        return bool(quietly(self.pr_find, slug, default=[None], failing=Error))

    def leave_for_next_run(self, slug, t):
        """A stop's end of a task in flight: its work is pushed and it stays in progress, for any run over it to take on at its
        next step (`left_by`). Stopping a run isn't handing its work to the user, so nothing pings them."""
        if not t["pr"]:
            t["pr"] = self.open_pr(slug)  # opened by a worker that was stopped before it reported it
        step, merging = self.step_of(slug, t), bool(t.get("merging"))
        self.finalize(slug, "stopped", "left for the next run" + (f", at its {step} step" if step else ""), keep_worktree=not merging,
                      keep_merge=merging)
        t["final"].update(step=step, settled=self.answered_for(slug))
        # A merging PR's head is pushed, and the host may delete the branch once merged: pushing it again would bring it back.
        if not merging:
            self.keep_work(slug, t, "the run stopped before this task's next step", stopped=True)

    def keep_work(self, slug, t, reason, pr=None, stopped=False):
        """Keeps what a dropped or stopped attempt did in git, where a retake resumes from it (`resume_point`): uncommitted
        changes as a WIP commit on the task's branch, the branch kept here and pushed as the run's setting says, the worktree
        removed. Most drops aren't the task's fault (main broken, the machine overloaded), and starting over loses the work.
        A drop doesn't push the branch of an open PR (`pr`, else the task's, else one the host finds or can't rule out): what
        goes on the PR is the user's to settle before the run takes it on again (`worktree_to_take`). A stop (`stopped`) does,
        as the next run goes on with it, but never a WIP commit, which a review of the PR would take for finished work. A
        worktree with unmerged paths is left as it is, and they are returned."""
        t["kept"], made = None, set()
        pr = pr or t["pr"]
        wt = t["worktree"]
        try:
            wip = False
            if self.vcs.is_dir(wt):
                at = self.at(wt)
                status = at.status_porcelain()
                if status.strip():
                    unmerged = self.unmerged(status)
                    if unmerged:
                        t["report"].append(f"worktree={wt} kept: it has unmerged paths, left uncommitted: {', '.join(unmerged)}")
                        return unmerged
                    if not self.onto_branch(wt, slug):
                        t["report"].append(f"worktree={wt} kept: it has uncommitted changes, and the branch {slug} couldn't be checked out there")
                        return
                    self.commit_wip(wt, reason)
                    wip = True
                elif quietly(at.log, "HEAD", exclude=(f"{REMOTE}/{self.default_branch()}",), limit=1):
                    if not self.onto_branch(wt, slug):  # commits on a detached HEAD, which removing the worktree would orphan
                        t["report"].append(f"kept={self.archive(slug, at.rev_parse('HEAD'))}: commits left off the branch {slug}")
                made = set(quietly(at.commits_made, default=[]))
                try:
                    self.vcs.worktree_remove(wt, force=False)
                except VcsError as e:
                    t["report"].append(f"worktree={wt} kept: {last_line(e)}")
            head = self.vcs.rev_parse(f"refs/heads/{slug}", check=False)
            commits = self.ahead_of_main(head)
            if not commits:
                self.vcs.branch_delete(slug)  # nothing on it that main doesn't have
                return
            on_pr = bool(pr) or self.may_have_pr(slug)
            pushed = None if on_pr and not stopped else self.push_kept(slug, commits, wip=not on_pr)
            if pushed:  # as `note_push` records an agent's: past an approved commit, they get a review
                shas = [sha for sha, _ in commits]
                t["pushes"] = sorted(made.intersection(shas[shas.index(pushed):]).union(t.get("pushes") or ()))
            t["kept"] = {"branch": slug, "head": head, "commits": len(commits), "wip": wip or commits[0][1].startswith(WIP_SUBJECT),
                         "pushed": pushed, "pr": pr}
            t["report"].append(f"kept={self.kept_line(slug, t['kept'])}")
        except Error as e:
            t["report"].append(f"failed=keep the dropped attempt's work: {str(e).splitlines()[0]}")

    def onto_branch(self, wt, slug):
        """Whether the worktree is on the task's branch, after moving a detached HEAD onto it: onto a new branch, or one
        the HEAD has all of (`sdd start --branch` made it, then the HEAD was detached)."""
        at = self.at(wt)
        current = at.symbolic_ref("HEAD")
        if current:
            return current == slug
        tip = self.vcs.rev_parse(f"refs/heads/{slug}", check=False)
        if tip and not at.merge_base_is_ancestor(tip, "HEAD"):
            return False
        return quietly(at.switch_create, slug, force=True, default=False) is None

    @staticmethod
    def unmerged(status):
        """The paths `status --porcelain` lists as unmerged, which `commit_wip` would commit with their conflict markers."""
        return [line[3:] for line in status.splitlines() if "U" in line[:2] or line[:2] in ("AA", "DD")]

    def commit_wip(self, wt, reason):
        why = (reason.strip().splitlines() or ["no reason"])[0]
        why = why if len(why) <= 150 else why[:149] + "…"
        # Hooks (lint, tests) are for finished work: this commit only keeps what was left.
        self.at(wt).commit_all(f"{WIP_SUBJECT} ({why})", ".", verify=False)

    def ahead_of_main(self, head):
        """(sha, subject) of each commit of `head` that main doesn't have, newest first."""
        if not head:
            return []
        lines = quietly(self.vcs.log, head, fmt="%H %s", exclude=(f"{REMOTE}/{self.default_branch()}",), default=[])
        return [tuple(line.split(" ", 1)) if " " in line else (line, "") for line in lines]

    def pushable(self, commits, remote=None, wip=True):
        """The newest of `commits` (`ahead_of_main`'s) the run's `push_dropped` lets leave the machine, or None: the WIP ones
        on top only with `all`, since uncommitted work may hold what was never meant to leave it (a secret not ignored), and
        any already in `remote`, the branch's pushed head. Without `wip`, not even with `all`."""
        policy = self.settings.get("push_dropped", PUSH_DROPPED[0])
        if policy == "all" and not wip:
            policy = "committed"
        wip_on_top = sum(1 for _ in itertools.takewhile(lambda c: c[1].startswith(WIP_SUBJECT), commits))
        for i, (sha, _) in enumerate(commits):
            if policy == "all" or (policy == "committed" and i >= wip_on_top) or (remote and self.is_ancestor(sha, remote)):
                return sha
        return None

    def push_kept(self, slug, commits, wip=True):
        """Pushes the kept branch up to what `pushable` allows. Returns the commit pushed, or None."""
        sha = self.pushable(commits, wip=wip)
        if not sha:
            return None
        return None if self.push(f"{sha}:refs/heads/{slug}", self.repo) else sha

    @staticmethod
    def kept_line(slug, kept):
        n = kept["commits"]
        where = ("pushed" if kept["pushed"] == kept["head"] else f"pushed up to {kept['pushed'][:12]}, the WIP commit local only" if kept["pushed"]
                 else "local only")
        return f"work kept on branch {slug} ({n} commit{'' if n == 1 else 's'}{', WIP' if kept['wip'] else ''}; {where})"

    def main_snapshot(self, slug):
        """The task as main has it when the run lets it go (dropped, left to the user, or another's): the run takes it again
        only once someone changed it there (released it, or changed its prerequisites since the pick) or added it, so a drop
        nobody acted on stays final."""
        rel = self.data_rel()
        info = self.list.get(slug)
        unseen, stamp = False, None
        if rel is not None:
            claimed, sha = self.claimed_on_main(slug, rel)
        else:
            stamp = self.claim_now(slug)
            claimed, sha = stamp is not None, None
            unseen = claimed and (info or {}).get("state") != "in-progress"
        # `after` is None when the run hasn't read main yet (a resume with the remote out of reach): no change can be told from it.
        return {"main": sha, "claimed": claimed, "claim": stamp, "unseen": unseen, "after": sorted(info["after"]) if info else None}

    def predates(self, snap):
        """Whether the run's view of main is older than `snap` (`main_snapshot`): a claim made since the last refresh isn't
        in it yet."""
        if snap["main"]:
            return not self.at(self.orch).merge_base_is_ancestor(snap["main"], self.run["main_seen"])
        return bool(snap.get("unseen"))

    def resume_point(self, slug, act=True, choice=None):
        """Where a pick of the task starts: (None, None) from main; ({"head", "reuse"}, None) on the task's branch at the
        head of an earlier attempt to resume, `reuse` when the worktree at the task's path is on it already; (None, why) when
        the task waits for the user: a worktree at its path on another branch, or one that can't be removed, a directory
        there that isn't a worktree, the branch checked out elsewhere, unmerged paths or an unfinished rebase there, work
        left uncommitted there behind a newer pushed head, or its local and pushed heads diverged. A branch with nothing main
        lacks isn't an attempt to resume.
        Only with `act` (a pick, for a task nobody else has) does it WIP-commit, remove or delete what it finds: another
        run's worker may be at work there. `choice`: the user's `--fresh` or `--from`, which names the start in place of the
        branch's heads (`chosen_point`), diverged ones included."""
        wt, ref, main = self.worktree(slug), f"refs/heads/{slug}", f"{REMOTE}/{self.default_branch()}"
        reuse, uncommitted, remote = False, False, self.remote_head(slug)
        for path, checked_out in list(self.worktrees()):
            here = os.path.realpath(path) == os.path.realpath(wt)
            if not here and checked_out != ref:
                continue
            if not self.vcs.is_dir(path):
                self.vcs.worktree_prune()
                continue
            if not here:
                return None, f"its branch {slug} is checked out in {path}: the run takes it once that checkout is on another branch or removed"
            status = self.at(wt).status_porcelain()
            # Both ahead of the branch check: a rebase detaches the HEAD until it ends, and its work isn't to be removed.
            unmerged = self.unmerged(status)
            if unmerged:
                return None, (f"the worktree at {wt} has unmerged paths: {', '.join(unmerged)}: resolve them there, `git add` them, "
                              f"and finish what left them (`git rebase --continue` for a rebase)")
            if any(self.vcs.is_dir(self.at(wt).git_path(d)) for d in ("rebase-merge", "rebase-apply")):
                return None, f"the worktree at {wt} has a rebase in progress: finish it there with `git rebase --continue`"
            if checked_out != ref:
                on = checked_out.removeprefix("refs/heads/") if checked_out else "a detached HEAD"
                return None, (f"the worktree of an earlier attempt at {wt} is on {on}, not on {slug}: save what you need from it, "
                              f"then `git worktree remove --force {wt}`")
            if status.strip():
                # Committed behind a newer pushed head, the work would read as diverged from it; how it goes on that head
                # is the user's call, and the refresh's look, which changes nothing, has to see the same wait.
                if not choice and remote and self.vcs.rev_parse(ref) != remote and self.is_ancestor(ref, remote):
                    # Not a stash, which leaves the worktree clean and ready without the work. The WIP subject keeps the
                    # commit under `push_dropped` (`pushable`).
                    return None, (f"the work left uncommitted in {wt} is behind {remote[:12]}, the newer head of {slug} on "
                                  f"{REMOTE}: commit it and rebase it there, with `git add -A && git commit --no-verify -m "
                                  f"'{WIP_SUBJECT}' && git rebase {REMOTE}/{slug}`, or discard it to resume without it")
                if act:
                    self.commit_wip(wt, "left uncommitted in its worktree, found at the retake")
                else:
                    uncommitted = True
            reuse = True
        if not reuse and self.vcs.lexists(wt):
            return None, f"{wt} is in the way, and isn't a worktree of the repo: save what you need from it, then remove it"
        local = self.vcs.rev_parse(ref, check=False)
        if local and not uncommitted and not self.ahead_of_main(local):
            if act:
                if reuse:
                    try:
                        self.vcs.worktree_remove(wt, force=False)
                    except VcsError as e:
                        return None, f"the worktree at {wt} couldn't be removed: {last_line(e)}"
                self.vcs.branch_delete(slug)
            reuse, local = False, None
        if choice:
            return self.chosen_point(slug, choice, local, remote, reuse, uncommitted)
        if remote and not self.ahead_of_main(remote):
            remote = None
        if local and remote and local != remote:
            if self.is_ancestor(local, remote):
                local = None
            elif self.is_ancestor(remote, local):
                remote = None
            else:
                return None, (f"its branch {slug} diverged: {local[:12]} here, {remote[:12]} on {REMOTE}: make {slug} the head to resume "
                              f"in both places (`git push --force {REMOTE} {slug}`, or `git branch -f {slug} {REMOTE}/{slug}`)")
        head = local or remote
        return ({"head": head, "reuse": reuse}, None) if head else (None, None)

    def chosen_point(self, slug, choice, local, remote, reuse, uncommitted=False):
        """`resume_point` for `--fresh` or `--from`: `head` is None to start from main, `aside` the heads left behind, which
        are archived, and `drop_remote` whether the pushed branch is in the way of a push from the new head. `uncommitted`:
        the pick will commit work on top of `local`, so it can be resumed even with nothing main lacks yet."""
        source = choice.get("from")
        head = None
        if source:
            head = {"local": local, "remote": remote}[source] if source in ("local", "remote") else \
                self.vcs.rev_parse(f"{source}^{{commit}}", check=False)
            if not head or not (self.ahead_of_main(head) or (source == "local" and uncommitted)):
                return None, f"--from {source} has no commits main lacks to resume (--fresh starts from main)"
        start = head or self.vcs.rev_parse(f"{REMOTE}/{self.default_branch()}")
        aside = list(dict.fromkeys(h for h in (local, remote) if h and self.ahead_of_main(h) and not self.is_ancestor(h, start)))
        drop_remote = bool(remote) and not self.is_ancestor(remote, start)
        return {"head": head, "reuse": reuse, "aside": aside, "drop_remote": drop_remote and remote}, None

    def remote_head(self, slug):
        """The head of the task's branch on the remote, fetched, or None when it isn't pushed."""
        # Tried once, as the old script did: the refresh that looks at an obstructed task again is the retry, and a wait
        # here would stall the loop past its injected sleep.
        try:
            # A branch that isn't there lists nothing: a failure isn't "not pushed", which would start the pick from main.
            heads = self.vcs.ls_remote(REMOTE, f"refs/heads/{slug}", retry=False)
            if not heads:
                return None
            # Unfetched, the head isn't here to compare with main, and the pushed attempt would read as nothing to resume.
            self.vcs.fetch(REMOTE, f"+refs/heads/{slug}:refs/remotes/{REMOTE}/{slug}", retry=False)
        except VcsError as e:
            if NETWORK_RE.search(e.detail):
                raise Unreachable(e.cmd, e.detail) from None
            raise
        return heads[0][0]

    def is_ancestor(self, a, b):
        return self.vcs.merge_base_is_ancestor(a, b)

    def archive(self, slug, head):
        """Keeps an earlier attempt's head as refs/sdd/attempts/<slug>/<n> before a retake works on its branch: whatever the
        retake does, starting over included, the earlier work stays. When the branch is pushed, so is the archive, up to what
        `pushable` lets leave the machine: a WIP commit nobody reviewed yet stays here as the drop left it."""
        pattern = f"{ATTEMPT_REFS}{slug}/"
        refs = self.vcs.for_each_ref(pattern)
        kept = [name for name, sha in refs if sha == head]  # a retake that failed is tried again on each refresh: one archive does
        names = [name for name, _ in refs]
        pushed = [sha for sha, _ in quietly(self.vcs.ls_remote, REMOTE, f"refs/heads/{slug}", retry=False, default=[])]
        if pushed:
            names += [name for _, name in quietly(self.vcs.ls_remote, REMOTE, f"{pattern}*", retry=False, default=[])]
        n = max((int(x[len(pattern):]) for x in names if x[len(pattern):].isdigit()), default=0) + 1
        ref = kept[-1] if kept else f"{pattern}{n}"
        self.vcs.update_ref(ref, head)
        shared = self.pushable(self.ahead_of_main(head), pushed[0]) if pushed else None
        if shared:
            self.push(f"{shared}:{ref}", self.repo)
        return ref

    def resume_on(self, slug, point):
        """The task's worktree on its branch at the head to resume, after archiving that head. Returns the archive ref."""
        head = point["head"]
        archived = self.archive(slug, head)
        self.set_aside(slug, point)
        self.put_on_branch(slug, head, point["reuse"], chosen="aside" in point)
        return archived

    def put_on_branch(self, slug, head, reuse, chosen=False):
        wt = self.worktree(slug)
        if reuse:
            at = self.at(wt)
            if at.rev_parse("HEAD") != head:
                if chosen:
                    at.reset_hard(head)  # what it had is archived (`set_aside`)
                else:
                    at.merge_ff_only(head)
        else:
            self.vcs.branch_force(slug, head)
            self.vcs.make_dir(self.wt_root)
            self.vcs.worktree_add(wt, branch=slug)

    def set_aside(self, slug, point):
        """Archives the heads a chosen start leaves behind, and deletes the pushed branch when a push from the new head
        couldn't fast-forward it, once the remote has its head archived."""
        refs = {head: self.archive(slug, head) for head in point.get("aside", [])}
        remote = point.get("drop_remote")
        if not remote:
            return refs
        archived = quietly(self.vcs.ls_remote, REMOTE, f"{ATTEMPT_REFS}{slug}/*", retry=False, default=[])
        if not any(sha == remote for sha, _ in archived):
            ref = refs.get(remote) or self.archive(slug, remote)
            failed = self.push(f"{remote}:{ref}", self.repo)
            if failed:
                raise failed
        failed = self.push(f":refs/heads/{slug}", self.repo, lease=(f"refs/heads/{slug}", remote))
        if failed:
            raise failed
        return refs

    def branch_at_main(self, slug, reuse, earlier):
        """The worktree of a claimed task whose earlier attempt left nothing to resume: on the task's branch at main, as its
        worker makes none. Returns what the worker is told."""
        main, final = f"{REMOTE}/{self.default_branch()}", (earlier or {}).get("final") or {}
        self.put_on_branch(slug, self.vcs.rev_parse(main), reuse)
        lines = [f"An earlier attempt left nothing on its branch: the worktree is on branch {slug} at {main}."]
        return lines + ([f"That attempt ended ({final['state']}): {final['reason']}"] if final else [])

    def fresh_on(self, slug, point, claimed):
        """The task's worktree for a `--fresh` start: on the branch at main for a claimed task, whose worker doesn't make
        one; else detached, with no branch, as a first pick's. Returns the archive refs of what it leaves behind."""
        wt, main = self.worktree(slug), f"{REMOTE}/{self.default_branch()}"
        refs = self.set_aside(slug, point)
        if claimed:
            self.put_on_branch(slug, self.vcs.rev_parse(main), point["reuse"], chosen=True)
        else:
            if point["reuse"]:
                self.vcs.worktree_remove(wt, force=False)
            self.vcs.branch_delete(slug)
            self.vcs.make_dir(self.wt_root)
            self.vcs.worktree_add(wt, main)
        return list(refs.values())

    def resume_lines(self, slug, head, archived, old):
        """What the worker resuming an earlier attempt is told: the branch and its commits, why that attempt ended, what
        changed on main since, and its PR (role-worker.md, "Resuming an earlier attempt")."""
        main = f"{REMOTE}/{self.default_branch()}"
        commits = self.ahead_of_main(head)
        lines = [f"It resumes an earlier attempt (role-worker.md, \"Resuming an earlier attempt\"): the worktree is on branch {slug} at "
                 f"{head[:12]}, kept as {archived} too; its {len(commits)} commit(s) not on {main} (`git log {main}..{head[:12]}`):"]
        lines += [f"  {sha[:12]} {subject}" for sha, subject in commits[:20]]
        if len(commits) > 20:
            lines.append(f"  … and {len(commits) - 20} more")
        if any(subject.startswith(WIP_SUBJECT) for _, subject in commits):
            lines.append("A WIP commit holds what that attempt left uncommitted: review it like the rest, it was never checked. Unless "
                         f"{REMOTE} has it already, take out of it what mustn't leave the machine before you push: pushed, it stays in the "
                         "branch's history, even once a later commit deletes it.")
        old = old or {}
        final = old.get("final") or {}
        if final.get("reason"):
            lines.append(f"That attempt ended ({final.get('state')}): {final['reason']}")
        lines += [line for line in old.get("report", []) if line.startswith("failed=")]
        changed = self.changed_since_drop(slug, old)
        if changed:
            lines.append(f"Changed on main since then: {changed}.")
        pr = (old.get("kept") or {}).get("pr") or old.get("pr") or self.branch_pr(slug)
        state, failed = [], None
        if pr:
            try:
                state = self.hosted("pr-state", pr).split()[:1]
            except Error as e:
                failed = e
        if failed:
            lines.append(f"It had PR #{pr}, whose state couldn't be read ({last_line(failed)}): `sdd host pr-state {pr}` tells. Still open, "
                         "push to it and report it as pr=, without opening another; closed without merging, open a new one.")
        elif state == ["closed"]:
            lines.append(f"Its PR #{pr} was closed without merging: open a new one; the old one keeps the reviews it had.")
        elif state and state[0] not in ("merged", "closed"):
            lines.append(f"Its PR #{pr} is still open on the branch: push to it and report it as pr=, without opening another.")
        lines.append(f"Merge {main} into the branch (never rebase), then keep, adapt or restart the work against the brief, and report "
                     "resumed=kept|adapted|restarted: <why>.")
        return lines

    def fresh_lines(self, slug, refs, old):
        """What the worker of a `--fresh` start is told."""
        final = (old or {}).get("final") or {}
        lines = [f"The user chose to start it over from {REMOTE}/{self.default_branch()}: don't build on an earlier attempt."]
        if refs:
            lines.append(f"Its work is kept as {', '.join(refs)}.")
        if final.get("reason"):
            lines.append(f"That attempt ended ({final.get('state')}): {final['reason']}")
        return lines

    def changed_since_drop(self, slug, old):
        """Which of the task file (but for its claim) and its specs main changed since the earlier attempt's drop, and the
        command that shows how; None when nothing did, or the drop's main isn't known."""
        since, rel = (old.get("dropped_on") or {}).get("main"), self.data_rel()
        now = self.run["main_seen"]
        if not since or rel is None or since == now:
            return None

        orch = self.at(self.orch)
        tasks, specs = os.path.join(rel, "tasks"), os.path.join(rel, "specs")

        def task_text(rev):
            files = quietly(orch.list_files, f"{tasks}/", rev=rev, default=[])
            path = next((f for f in files if os.path.basename(f) == f"{slug}.md"), None)
            text = quietly(orch.read_file, path, rev=rev, default="", failing=FileNotFoundError) if path else ""
            return [line for line in text.splitlines() if not line.startswith("claimed:")]

        changed = ["the task file"] if task_text(since) != task_text(now) else []
        for spec in self.list.get(slug, {}).get("spec", []):
            path = f"{specs}/{spec}.md"
            if not quietly(orch.diff_quiet, since, now, path, default=True):
                changed.append(path)
        if not changed:
            return None
        return f"{', '.join(changed)} (`git diff {since[:12]} {REMOTE}/{self.default_branch()} -- {tasks} {specs}` shows how)"

    @staticmethod
    def lost_again(t):
        """Whether the run had already lost the task to someone's claim when it last took it."""
        return (t.get("earlier") or [{}])[-1].get("state") == "taken"

    def retake_line(self, slug, t, once="it is ready"):
        """How a task the run let go, and main has unclaimed, goes on in this run."""
        with contextlib.suppress(Failure):
            if self.retakeable(slug, t) and self.in_scope(slug) and not self.skips_for_needs(slug):
                return f"this run takes it again once {once}, if it is still going"
        return f"`sdd orchestrate add {slug} --run {self.name}` has this run take it again"

    def retakeable(self, slug, t):
        if t.get("retake"):
            return True
        snap = t.get("dropped_on")
        if not snap:
            return False
        if self.predates(snap):
            return False
        # Those at the pick: a release that re-plans it while in flight is on main by the drop. A record from before they were
        # kept has only the drop's.
        before = t.get("after", snap["after"])
        # Ready now, so a task claimed at the drop has been released since.
        if snap["claimed"] or (before is not None and before != sorted(self.list.get(slug, {}).get("after", []))):
            return True
        return (t.get("final") or {}).get("state") == "dropped" and self.redefined(slug, snap)

    def redefined(self, slug, snap):
        """Whether main changed the task's file or specs after the drop, by commit, as `forward_changes` tells."""
        rel = self.data_rel()
        if rel is None or not snap["main"]:
            return False
        orch, main = self.at(self.orch), self.run["main_seen"]
        files = quietly(orch.list_files, os.path.join(rel, "tasks") + "/", rev=main, default=[])
        paths = [f for f in files if os.path.basename(f) == f"{slug}.md"]
        paths += [os.path.join(rel, "specs", f"{s}.md") for s in self.list.get(slug, {}).get("spec", [])]
        for path in paths:
            commit = quietly(orch.log, main, "%H", limit=1, path=path)
            if commit and not orch.merge_base_is_ancestor(commit[0], snap["main"]):
                return True
        return False

    def finalize(self, slug, state, reason, keep_worktree=False, keep_merge=False):
        t = self.run["tasks"][slug]
        if (t["queued"] or t.get("merging")) and state in ("user", "dropped", "stopped") and not keep_merge:
            # Nothing watches it from here on, so a commit pushed later would land unreviewed. `queued` alone: the merge
            # may have been asked by a driver that died before saving it.
            self.withdraw_merge(t["pr"])
            t["merging"] = None
        if t["agent"]:
            limit = None if self.runner.alive(t["agent"]["pid"]) else self.runner.usage_limit(t["agent"]["log"])
            if limit:  # ended unread: what it says of the account holds for the run's other tasks
                self.hit_usage_limit(t["agent"], limit)
            self.runner.stop(t["agent"]["pid"])
            self.hand_back(t, t["agent"])
            self.agent_ended(slug, t)
        t["final"] ={"state": state, "reason": reason, "at": self.clock()}
        t["queued"], t["dropped_on"] = False, None
        if state != "merged":
            try:
                t["dropped_on"] = self.main_snapshot(slug)
            except Error:
                pass  # a drop runs from guard's failure handler too, where a failure here would stop the driver; without a snapshot the task isn't taken again
        self.release_owner(t)
        if self.vcs.is_dir(t["worktree"]) and not keep_worktree:
            try:
                self.vcs.worktree_remove(t["worktree"], force=False)
            except VcsError:
                t["report"].append(f"worktree={t['worktree']} kept: it has uncommitted changes")
            else:
                if state == "merged":
                    self.vcs.branch_delete(slug)

    # --- picking -----------------------------------------------------------------------------

    def fill_slots(self):
        self.take_on_waiting()
        while self.free_slot():
            slug = self.pick()
            if not slug:
                return
            if self.claimed_elsewhere(slug):
                self.skip(slug, "claimed by another run or session")
                continue
            # The pick is saved before this run looks at the runs here, and each of them does the same: of two runs picking
            # the task at once, the later look sees the other's pick, so they never both touch its worktree. Both may give
            # it up; the refresh looks again (adr: 2026-11-25-runs-share-a-repo-through-git).
            self.run["picking"] = slug
            self.save()
            try:
                if not self.take(slug):
                    return
            finally:
                self.run.pop("picking", None)

    def take(self, slug, forced=None):
        """The pick `fill_slots` saved, or a forced one (`take_forced`): the task's worktree, its record and its worker. False
        when the remote is out of reach."""
        held = self.run_elsewhere(slug)
        if held:
            self.run.setdefault("elsewhere", {})[slug] = held
            self.notice(f"{slug}: not taken, {held}", slug=slug)
            return True
        wt, old = self.worktree(slug), self.run["tasks"].get(slug)
        choice = forced["choice"] if forced else self.run.get("chosen", {}).get(slug)
        fresh = bool(choice) and bool(choice.get("fresh"))
        # An earlier attempt of another run here, or of this run's earlier start, when this run has none.
        earlier = old or (newest_record(self.every_run(), slug) or (None, None, None))[2]
        try:
            prs = self.pr_find(slug) if choice else []
            if prs:  # the chosen start would delete or leave behind the PR's branch
                self.skip(slug, f"it has an open PR (#{', #'.join(prs)}), which --fresh and --from don't apply to: close it for the run "
                          "to start the task as you chose", blocking=True)
                return True
            try:
                point, why = self.resume_point(slug, choice=choice)
            except errors.Unreachable:
                raise
            except FAILED as e:
                # As the refresh's look, which tries again at each refresh: a ref locked by another fetch passes.
                point, why = None, f"its earlier attempt couldn't be looked at: {str(e).splitlines()[0]}"
            if why:
                if forced:  # `force_changed` looked just before, so this passes or `take_forced` refuses it next
                    self.skip(slug, why, blocking=True)
                else:
                    self.obstruct(slug, why)
                return True
            if forced:  # as the look above left it, its WIP commit included: a try cut short below is no change of the user's
                forced.update(self.point_key(slug, point))
            resume, head = None, point["head"] if point else None
            if fresh:
                refs = self.fresh_on(slug, point, bool(forced))
                resume = self.fresh_lines(slug, refs, earlier)
            elif head:
                archived = self.resume_on(slug, point)
                resume = self.resume_lines(slug, head, archived, earlier)
        except errors.Unreachable as e:
            self.unreachable(e)
            return False
        except FAILED as e:
            self.skip(slug, f"its earlier attempt couldn't be resumed: {str(e).splitlines()[0]}", blocking=True)
            return True
        if not head and not fresh:
            self.vcs.make_dir(self.wt_root)
            try:
                if not forced:
                    self.vcs.worktree_add(wt, f"{REMOTE}/{self.default_branch()}")
                else:  # claimed, so its worker makes no branch
                    resume = self.branch_at_main(slug, bool(point and point["reuse"]), earlier)
            except VcsError as e:
                self.skip(slug, f"its worktree {wt} couldn't be created: {e.detail}")
                return True
        task = self.new_task(slug, wt)
        task["pushes"] = list((earlier or {}).get("pushes") or ())
        if resume:
            task["resume"] = resume
        resuming = f", resuming branch {slug} at {head[:12]}" if head else ", starting from main" if fresh or forced else ""
        if forced:
            task.update(seen_in_progress=True, owner_ref=self.owner_ref(slug))
        if old:
            # Let go and taken again: the time in between was on the user, and a retake isn't a new pick.
            task.update(started=old["started"], agents=old.get("agents", []), report=old["report"], earlier=old.get("earlier", []) + [old["final"]],
                        user_seconds=old.get("user_seconds", 0) + self.clock() - old["final"]["at"])
        else:
            self.run["picked"] += 1
            if forced:
                task["earlier"] = earlier.get("earlier", []) + [earlier["final"]]
        if forced:
            del self.run["forced"][slug]
            self.notice(f"{slug}: forced by you over the drop ({earlier['final']['reason']}): the run takes it{resuming}", slug=slug)
        elif old:
            self.notice(f"{slug}: {old.get('retake') or 're-planned on main and ready again'}: the run takes it again{resuming}", slug=slug)
        elif head:
            self.notice(f"{slug}: an earlier attempt left work on its branch: the worker resumes it{resuming}", slug=slug)
        self.run.get("chosen", {}).pop(slug, None)
        # Saved as soon as the worktree is there and again once the worker is: a driver dying between them finds the task
        # on restart and starts its worker, rather than a worktree in the way of a new pick, or a second worker.
        self.run.pop("picking", None)
        self.save()
        self.guard(slug, self.advance, slug, task)
        self.save()
        return True

    def free_slot(self):
        return (len(self.in_flight()) < self.settings["concurrency"] and not self.run.get("unreachable")
                and not self.usage_limit_holds())

    def resume_answered_holds(self, advance):
        """This run's own holds on a question now answered take the free slots before anything else the run takes on."""
        paused = self.store.control().get("paused", [])
        for slug, t in list(self.tasks()):
            q = self.answered_hold(t)
            if q and self.free_slot():
                self.resume_held(slug, t, q)
                if advance and not t["held"] and not t["final"] and slug not in paused:
                    self.guard(slug, self.advance, slug, t)

    def take_on_waiting(self):
        """PRs the run waits to take on take the free slots before any new pick, whatever freed them (a merge, a hold, a
        drop): this run's own holds on a question now answered, then those `adopt` found waiting only for a slot (held,
        left by an ended run, or added). Left to the refresh, they waited behind new picks until nothing was left to pick,
        as every freed slot was refilled in the pass that freed it."""
        paused = self.store.control().get("paused", [])
        try:
            self.resume_answered_holds(advance=True)
            for slug in sorted(self.slot_waits):
                if not self.free_slot():
                    return
                got = self.adopt_one(slug)
                # "later": the remote couldn't tell; it stays, so the run neither forgets it nor ends before it is taken on.
                if got != ("waits", "for a free slot") and got[0] != "later":
                    self.slot_waits.discard(slug)
                if got[0] == "taken" and slug not in paused:
                    self.guard(slug, self.advance, slug, self.run["tasks"][slug])
            for slug in list(self.run.get("forced", {})):
                if not self.free_slot():
                    return
                if self.queue_forced(slug):
                    self.take_forced(slug)
        except errors.Unreachable as e:
            self.unreachable(e)

    def obstruct(self, slug, why):
        # Not skipped for good: each refresh looks again, and the run takes the task once the user cleared it.
        self.run.setdefault("obstructed", {})[slug] = why
        self.notice(f"{slug}: waits for you: {why}; this run takes it then, if it is still going", slug=slug, blocking=True)

    def skip(self, slug, why, blocking=False):
        """Leaves the task out until the next refresh, when `fill_slots` tries it again."""
        self.run.setdefault("skipped", {})[slug] = why
        if self.skips_said.get(slug) != why:
            self.skips_said[slug] = why
            self.notice(f"{slug}: skipped, {why}", slug=slug, blocking=blocking)

    def over_budget(self):
        budget = self.settings.get("budget")
        if not budget:
            return False
        if budget.get("tasks") is not None:
            return self.run["picked"] >= budget["tasks"]
        return self.clock() - self.run["started"]["at"] >= budget["seconds"]

    def held_elsewhere(self, slug):
        """Who else has the task, or None: another run going here that works on it (`run_elsewhere`), or a claim pushed
        since the last refresh."""
        return self.run_elsewhere(slug) or ("claimed by another run or session" if self.claimed_elsewhere(slug) else None)

    def run_elsewhere(self, slug):
        """Which other run going here works on the task, or None: the one with its newest record (`run_having`), or one
        picking it, whose record comes only once the task's worktree is ready. Before its worker claims, only that run's
        state says so."""
        runs = self.runs()
        found = run_having(runs, slug, self.name)
        if found and found[3]:
            return f"worked on by run {found[0]}"
        picking = [name for name, state in runs if name != self.name and state.get("picking") == slug and is_going(state)]
        return f"worked on by run {picking[0]}" if picking else None

    def claimed_elsewhere(self, slug):
        """Whether a claim of the task is pushed since the last refresh, as a claim branch or on main.
        It narrows the window in which two runs pick the same task; the claim itself is the lock. A claim branch a gone
        run left is freed (`free_left_claim`), and doesn't count."""
        rel = self.data_rel()
        if rel is None:
            return False
        listed = quietly(self.at(self.orch).ls_remote, REMOTE, f"refs/heads/claim/{slug}", retry=False)
        if listed and not self.free_left_claim(slug, rel, listed[0][0]):
            return True
        return self.claimed_on_main(slug, rel)[0]

    def free_left_claim(self, slug, rel, sha):
        """Deletes the task's claim branch, at `sha`, which closes its PR, when its claim names a gone run of this machine
        (`lock_left`), or this run, none of whose workers has a task it picks: a worker stopped before its claim merged
        leaves it, nobody merges it, and the next worker's claim couldn't push past it. True once it is deleted."""
        orch, ref = self.at(self.orch), f"refs/heads/claim/{slug}"
        if quietly(orch.fetch, REMOTE, ref, retry=False, fetch_head=False, default=False) is False:
            return False
        text = quietly(orch.read_file, os.path.join(rel, "tasks/in-progress", f"{slug}.md"), rev=sha, default="", failing=FileNotFoundError)
        holder = claim_run(claimed_field(text))
        if not holder or (holder != self.me and not self.lock_left(holder, slug)):
            return False
        if self.push(f":{ref}", lease=(ref, sha)):
            return False  # the next refresh looks again
        self.notice(f"{slug}: the claim PR {describe_holder(holder)} left unmerged is closed: the run claims the task anew", slug=slug)
        return True

    def claimed_on_main(self, slug, rel):
        """Whether the remote's main has the task in progress, and that main's commit; the run's own view of main
        is as old as its last refresh."""
        main, orch = self.default_branch(), self.at(self.orch)
        quietly(orch.fetch, REMOTE, main, retry=False)
        sha = orch.rev_parse(f"{REMOTE}/{main}")
        return orch.cat_file_exists(f"{sha}:{os.path.join(rel, 'tasks/in-progress', f'{slug}.md')}"), sha

    def named(self):
        """The tasks the user named: given at the start, as targets wherever from, or added. Naming a task is the user
        saying they'll provide what it needs, so its `needs` don't skip it."""
        return set(self.settings["slugs"]) | set(self.settings["targets"]) | set(self.run.get("added", []))

    def candidates(self):
        """(slug, why it can't start or None), in pick order."""
        named = self.named()
        rows = []
        if self.run["targets"]:
            for target, info in self.run["targets"].items():
                if info["paused"] or info["reached"] or info.get("outside"):
                    continue
                rows += [(r, target) for r in self.ready(target)["ready"]]
        else:
            allowed = set(self.run["allowed"] or [])
            rows = [(r, None) for r in self.ready()["ready"] if r["slug"] in allowed]
        # Sharing a spec doesn't hold a task back: the plan orders overlapping tasks with `after:`.
        seen = set()
        for r, target in rows:
            slug = r["slug"]
            if slug in seen:
                continue
            seen.add(slug)
            old = self.run["tasks"].get(slug)
            if (old and not self.retakeable(slug, old)) or slug in self.run.get("skipped", {}):
                continue
            if slug in self.run.get("obstructed", {}):
                yield slug, target, f"waits for you: {self.run['obstructed'][slug]}"
                continue
            if slug in self.run.get("elsewhere", {}):
                yield slug, target, self.run["elsewhere"][slug]
                continue
            if r["needs"] and slug not in named:
                yield slug, target, f"needs {', '.join(r['needs'])}"
                continue
            yield slug, target, None

    def pick(self):
        if self.stopping():
            return None
        over = self.over_budget()
        for slug, _, why in self.candidates():
            # A retake goes on with a task the budget already counted.
            if why is None and (not over or slug in self.run["tasks"]):
                return slug
        return None

    # --- status, report, end -----------------------------------------------------------------

    def raised_questions(self):
        """The open questions added on main since the run started, read once per snapshot: the status is written at
        every pass."""
        snap = None
        with contextlib.suppress(Error):
            snap = self.data()
            if self.raised[0] is not snap:
                added = questions_added_since(self.project(), self.run["started"]["main"])
                self.raised = (snap, [q for q in plain(ops.questions(snap.files)) if q["slug"] in added])
        return self.raised[1] if snap is not None and self.raised[0] is snap else []

    def conflicts(self):
        """Pairs of pushed in-flight branches git can't merge cleanly with each other."""
        pairs = []
        heads, orch = {}, self.at(self.orch)
        for slug, t in self.tasks():
            head = orch.rev_parse(f"refs/remotes/{REMOTE}/{slug}", check=False) if t["pr"] else None
            if head:
                heads[slug] = head
        names = sorted(heads)
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                tree, files = orch.merge_tree(heads[a], heads[b])
                if files:
                    pairs.append({"a": a, "b": b, "files": files})
        return pairs

    def status(self):
        control = self.store.control()
        queue = []
        named = self.named()
        with contextlib.suppress(Error):
            for slug, target, why in self.candidates():
                queue.append({"slug": slug, "title": self.list.get(slug, {}).get("title", ""), "target": target, "waits": why or "next free slot"})
            for target, info in self.run["targets"].items():
                if info["reached"]:
                    continue
                r = self.ready(target)
                listed = {q["slug"] for q in queue} | {x["slug"] for x in r["ready"]} | set(self.run["tasks"])
                for slug in r.get("closure", []):
                    if slug in listed:
                        continue
                    # A named task runs whatever it needs, so its `needs` hold nothing up.
                    stuck = [w for w in r["stuck"].get(slug, []) if not (slug in named and w.startswith("needs "))]
                    why = stuck or [f"prerequisite {p}" for p in self.list.get(slug, {}).get("after", [])
                                    if self.list.get(p, {}).get("state") != "done"]
                    queue.append({"slug": slug, "title": self.list.get(slug, {}).get("title", ""), "target": target, "waits": "; ".join(why)})
        new_on_main = []
        if self.run["allowed"] is not None and not self.settings["slugs"]:
            new_on_main = sorted(s for s, t in self.list.items() if t["state"] in ("todo", "tech-debt", "bug") and s not in self.run["allowed"])
        # A finished run takes nothing in: the command is for one still going.
        add_new = f"sdd orchestrate add --run {self.name} {' '.join(new_on_main)}" if new_on_main and not self.run["finished"] else None
        conflicts = []
        with contextlib.suppress(Error):
            conflicts = self.conflicts()
        known = {(c["a"], c["b"]) for c in self.run.get("conflicts", [])}
        for c in conflicts:
            if (c["a"], c["b"]) not in known:
                self.notice(f"{c['a']} and {c['b']} conflict in {', '.join(c['files']) or 'some files'}: the one that lands second comes back from the host for a fix")
        self.run["conflicts"] = conflicts
        blockers = {"blockers": []}
        with contextlib.suppress(Error):
            blockers = plain(ops.blockers(self.data()))
        flight, held, done = [], [], []
        for slug, t in self.run["tasks"].items():
            row = {"slug": slug, "title": self.list.get(slug, {}).get("title", ""), "user_review": self.list.get(slug, {}).get("user_review", ""),
                   "pr": t["pr"], "risk": t.get("risk"), "report": t["report"],
                   "picked": t["started"], "time": self.timing(t), "agents": t.get("agents", []), "earlier": t.get("earlier", [])}
            if t["final"]:
                done.append({**row, **t["final"]})
            elif t["held"]:
                held.append({**row, "question": t["held"]})
            else:
                agent = t["agent"] or {}
                step = agent.get("role") or ("merging" if t.get("merging") else "to merge" if t["queued"] else "waiting")
                flight.append({**row, "step": step, "round": agent.get("round"), "since": agent.get("started", t["started"]), "model": agent.get("model"),
                               "paused": slug in control.get("paused", [])})
        return {"run": self.name, "graph": self.graph(queue, flight, held, done), "ui": self.run.get("ui"), "at": self.clock(), "started": self.run["started"], "settings": self.settings, "pid": self.run["pid"], "finished": self.run["finished"],
                "stopping": self.stopping(), "targets": self.run["targets"], "queue": queue, "in_flight": flight, "held": held, "done": done,
                "conflicts": conflicts, "new_on_main": new_on_main, "add_new_on_main": add_new, "blocking_questions": blockers["blockers"], "raised_questions": self.raised_questions(),
                "never_started": self.run.get("never_started") or {}, "blocked": self.run.get("blocked"),
                "usage_limit": self.run.get("usage_limit") and {**self.run["usage_limit"], "trying": self.trying_usage_limit()},
                "notices": self.run["notices"][-50:]}

    def timing(self, t):
        """Seconds since the run picked the task up: its agents' by role, those it waited on the user (held, or left to them
        before a rework), and the rest waiting (checks, merge, a free slot, the remote). `now` names the one still growing."""
        end = t["final"]["at"] if t["final"] else self.clock()
        agents = {}
        for a in t.get("agents", []):
            agents[a["role"]] = agents.get(a["role"], 0) + (a["ended"] or end) - a["started"]
        user = t.get("user_seconds", 0) + (end - t["held_since"] if t.get("held_since") else 0)
        total = end - t["started"]
        now = None if t["final"] else t["agent"]["role"] if t["agent"] else "user" if t["held"] else "waiting"
        return {"total": total, "agents": agents, "user": user, "waiting": max(0, total - sum(agents.values()) - user), "now": now}

    def graph(self, queue, flight, held, done):
        """The run's tasks and what they wait on, for the progress page: one node per task, an edge from each
        prerequisite to the task that needs it."""
        nodes = {}
        for kind, items in (("done", done), ("flight", flight), ("held", held), ("queue", queue)):
            for i in items:
                state = i.get("state") if kind == "done" else i.get("step") if kind == "flight" else "held" if kind == "held" else i["waits"]
                nodes[i["slug"]] = {"slug": i["slug"], "title": i["title"], "kind": kind, "state": state}
        for slug in self.run["allowed"] or []:  # the queue lists only what could start now; the rest of the run waits behind it
            info = self.list.get(slug)
            if slug in nodes or not info or info["state"] not in ("todo", "tech-debt", "bug"):
                continue
            unmet = [p for p in info["after"] if self.list.get(p, {}).get("state") != "done"]
            nodes[slug] = {"slug": slug, "title": info.get("title", ""), "kind": "queue", "state": "; ".join(f"prerequisite {p}" for p in unmet) or "waiting"}
        edges = [[p, slug] for slug in nodes for p in self.list.get(slug, {}).get("after", []) if p in nodes]
        return {"nodes": list(nodes.values()), "edges": edges}

    def write_status(self):
        self.store.write("status.json", self.status())

    def finish_if_done(self):
        """Ends the run once every task in it is done or the user stops it; one that nothing of its own can move before that
        stays, whatever holds its tasks, and alerts (`alert_blocked`)."""
        if any(t["agent"] for _, t in self.tasks()):
            return self.moving()
        movable = [s for s, t in self.tasks() if not t["held"]]
        if self.stopping():
            for slug in movable:
                self.leave_for_next_run(slug, self.run["tasks"][slug])
            return self.end("stopped")
        if self.last_refresh is None:
            return False  # a merge just made more ready, which only the next refresh sees
        answered = [s for s, t in self.tasks() if t["held"] and self.questions.get(t["held"], {}).get("state") == "answered"]
        if answered:
            self.last_refresh = None  # `take_on_waiting` couldn't take them on: it tries again after a refresh
            return self.moving()
        if movable or self.pick() or any(self.queue_forced(s) for s in self.run.get("forced", {})):
            return self.moving()
        if self.slot_waits:
            # The slots are free now, and a slot freed without a merge (a hold, a drop) doesn't refresh by itself.
            self.last_refresh = None
            return self.moving()
        holds = self.blocked_on()
        if holds:
            self.alert_blocked(holds)
            return False
        return self.end("done")

    def unstarted(self, scope, ending=False, released=()):
        """What holds each task of `scope` the run hasn't started (or gave up as another's) and that isn't done: {slug:
        reasons}. `ending`: for the report of this run's end, which lists the tasks skipped for their `needs` in a section of
        its own, and a prerequisite of `scope` someone else has in progress on its own line; before the end, that prerequisite
        holds the task as one outside the run does. `released`: tasks the run let go that main has unclaimed, added to the
        result with what holds them now, if anything."""
        waits = {slug: why for slug, _, why in self.candidates()}
        mine = {s for s, t in self.run["tasks"].items() if ending or (t["final"] or {}).get("state") != "taken"}
        unstarted = [s for s in dict.fromkeys(scope) if s not in mine and self.list.get(s, {}).get("state") != "done"]
        never, named = {}, self.named()
        for s in [*unstarted, *released]:
            if ending and (waits.get(s) or "").startswith("needs "):
                continue
            info = self.list.get(s)
            if not info:
                never[s] = ["it isn't a task on main any more"]
                continue
            if s in self.run.get("forced", {}):
                unmet = self.unmet(s)
                never[s] = [f"forced, it waits on {', '.join(unmet)}" if unmet else "forced, it waits to be taken"]
                continue
            if info["state"] == "in-progress":
                never[s] = [f"it {self.held_outside(s, info, ending=ending)['text']}"]
                continue
            reasons = []
            with contextlib.suppress(Error):
                stuck = self.ready(s)["stuck"].get(s, [])
                # A task the user named or added runs whatever it needs (`candidates`), so its `needs` held nothing up.
                reasons += [r for r in stuck if not (s in named and r.startswith("needs "))]
            for p in info["after"]:
                pre, t = self.list.get(p), self.run["tasks"].get(p)
                if not pre or pre["state"] == "done":
                    continue  # an unknown one is in `stuck`
                if p in unstarted and (ending or pre["state"] != "in-progress"):
                    if (waits.get(p) or "").startswith("needs "):
                        reasons.append(f"prerequisite {p} is skipped: it {waits[p]}")
                    else:
                        reasons.append(f"waits on {p}, which never started" + ("" if s in released else " either"))
                elif t and t["held"]:
                    reasons.append(f"prerequisite {p} is held on question {t['held']}")
                elif t and t["final"] and t["final"]["state"] != "taken":
                    words = {"user": "is left to you", "closed": "had its PR closed by you", "dropped": "was dropped", "stopped": "was stopped"}.get(t["final"]["state"], f"ended {t['final']['state']}")
                    reasons.append(f"prerequisite {p} {words} in this run")
                elif pre["state"] == "in-progress":
                    reasons.append(f"prerequisite {p} {self.held_outside(p, pre, ending=ending)['text']}")
                else:
                    reasons.append(f"prerequisite {p} isn't in this run")
            if s in self.run.get("obstructed", {}):
                reasons.append(f"waits for you: {self.run['obstructed'][s]}")
            if s in self.run.get("skipped", {}):
                reasons.append(f"skipped: {self.run['skipped'][s]}")
            if s in self.run.get("elsewhere", {}):
                reasons.append(self.run["elsewhere"][s])
            if not reasons and s in self.run["tasks"] and s not in released:
                t = self.run["tasks"][s]  # taken, by a claim main doesn't have yet
                reasons.append(t["final"]["reason"] + (f"; {self.retake_line(s, t)}" if self.lost_again(t) else ""))
            if not reasons and s not in released:
                reasons.append("the run's budget was spent before it started" if self.over_budget() else "the run ended before it started")
            never[s] = reasons
        return never

    def blocked_on(self):
        """What holds each task of the run that isn't done, once nothing of its own can move: {slug: reasons}. Empty once
        they all are, and the run ends. A listed task removed on main is none of them: there is nothing left to do."""
        holds, released, scope = {}, [], list(self.run["allowed"] or [])
        for slug, t in self.run["tasks"].items():
            state = (t["final"] or {}).get("state")
            if self.list.get(slug, {}).get("state") in (None, "done") or state in ("merged", "taken"):
                continue
            pr = f"its PR #{t['pr']}" if t["pr"] else "it"
            done_with = {"user": "is left to you", "closed": "was closed"}.get(state, "was dropped")
            holds[slug] = [f"{pr} is held on question {t['held']}" if not state else f"{pr} {done_with}: {t['final']['reason']}"]
            snap = t.get("dropped_on")
            if state and self.list[slug]["state"] != "in-progress" and not (snap and snap["claimed"] and self.predates(snap)):
                released.append(slug)
        for target, info in self.run["targets"].items():
            if info["reached"]:
                continue
            if info["paused"]:
                holds.setdefault(target, []).append(f"the target {info['paused']}")
            else:
                scope += sorted(self.plan(target))
        # With the PRs it waits to take on, which its list may not have: an ended run's, say.
        scope += [s for s, info in self.list.items() if info["state"] == "in-progress" and self.covers(s)]
        why = self.unstarted(scope, released=released)
        for slug in released:
            waiting_on = [target for target, info in self.run["targets"].items()
                          if not info["reached"] and target in self.list and slug in self.plan(target)]
            if waiting_on and all(self.run["targets"][target]["paused"] for target in waiting_on):
                # Nothing of a paused target's plan is picked, whatever else holds it. A target's own pause is in `holds`.
                holds[slug] += [f"target {target}, which waits on it, is paused" for target in waiting_on if target != slug]
            else:
                holds[slug] += why[slug]
            holds[slug].append(self.retake_line(slug, self.run["tasks"][slug], "that clears" if len(holds[slug]) > 1 else "it is ready"))
        return holds | {s: r for s, r in why.items() if s in self.list and s not in holds}

    def alert_blocked(self, holds):
        """A run that nothing of its own can move stays, as its tasks may start once what holds them moves, and tells the
        session watching it through a blocking notice: once it is blocked, and again after every BLOCKED_ALERT_SECONDS
        with nothing moving, so a task that will never start doesn't keep it going unseen."""
        now, blocked = self.clock(), self.run.get("blocked")
        if blocked and now - blocked["alerted"] < BLOCKED_ALERT_SECONDS:
            blocked["holds"] = holds
            return
        since = blocked["since"] if blocked else now
        head = (f"still blocked, nothing moved for {round((now - since) / 60)} min" if blocked else
                "blocked: none of its tasks can start or move; the run waits for what holds them and says so again "
                f"after {BLOCKED_ALERT_SECONDS // 60} min with nothing moving")
        self.notice(head + ":\n" + "\n".join(f"  {s}: {'; '.join(r)}" for s, r in holds.items()), blocking=True)
        self.run["blocked"] = {"since": since, "alerted": now, "holds": holds}
        self.write_status()  # the pass wrote it before it knew

    def moving(self):
        if self.run.get("blocked"):
            self.run["blocked"] = None
            self.write_status()  # the pass wrote it before it knew
        return False

    def end(self, how):
        if self.run.get("withdrawals"):  # nothing would retry them after the run
            return self.moving()
        self.run["blocked"] = None
        # For the report and the end's ping. A run with targets has no list: the report says what holds each target. The
        # PRs it waited to take on are in it too.
        with contextlib.suppress(Error):
            self.run["never_started"] = self.unstarted((self.run["allowed"] or []) + [s for s in self.run.get("take_on", [])
                                                                                    if s not in self.run["targets"]], ending=True)
        self.run["finished"] = {"at": self.clock(), "how": how}
        escalations = []
        with contextlib.suppress(Error):
            escalations = format_escalations(ops.escalations(self.data().files))
        status = self.status()
        self.store.write_text("report.md", report(status, escalations[:1]))
        self.store.write("status.json", status)
        self.save()
        self.vcs.worktree_remove(self.orch)
        never = len(status["never_started"])
        self.notifier.ping(f"run {how}: {sum(1 for d in status['done'] if d['state'] == 'merged')} merged, {len(status['held'])} held"
                           + (f", {never} never started" if never else ""))
        return True

    def loop(self):
        while True:
            if self.tick():
                return
            deadline = self.clock() + REFRESH_SECONDS
            stamp = self.store.mtime("control.json")
            while self.clock() < deadline:
                self.sleep(POLL_SECONDS)
                ended = [t for _, t in self.tasks() if t["agent"] and not self.runner.alive(t["agent"]["pid"])]
                if ended or self.store.mtime("control.json") != stamp:
                    break


def report(status, escalations):
    lines = ["# Orchestrated run", ""]
    lines += ["| Task | PR | Risk | State | Notes |", "|---|---|---|---|---|"]
    for d in status["done"]:
        lines.append(f"| {d['slug']} | {d['pr'] and '#' + str(d['pr']) or ''} | {d['risk'] or ''} | {d['state']}: {d['reason']} | {'; '.join(d['report'])} |")
    for h in status["held"]:
        lines.append(f"| {h['slug']} | #{h['pr']} | {h['risk'] or ''} | held on {h['question']} | {'; '.join(h['report'])} |")
    for f in status["in_flight"]:
        lines.append(f"| {f['slug']} | {f['pr'] and '#' + str(f['pr']) or ''} | {f['risk'] or ''} | in flight: {f['step']} | {'; '.join(f['report'])} |")
    proposed = [line for d in status["done"] if d["state"] == "merged" for line in d["report"] if line.startswith("proposed=")]
    if proposed:
        lines += ["", "## Decisions awaiting acceptance", *[f"- {p.split('=', 1)[1]}" for p in proposed]]
    yours = [d for d in status["done"] if d["state"] == "user" and d.get("user_review")]
    if yours:
        lines += ["", "## Left for your review", *[f"- {d['slug']}: {d['user_review']}" for d in yours]]
    skipped = [q for q in status["queue"] if q["waits"].startswith("needs")]
    if skipped:
        lines += ["", "## Skipped for their needs", *[f"- {q['slug']}: {q['waits']}" for q in skipped]]
    if status.get("never_started"):
        lines += ["", "## Never started", *[f"- {s}: {'; '.join(reasons)}" for s, reasons in status["never_started"].items()]]
    if status.get("new_on_main"):
        lines += ["", "## New on main since the run started"]
        if status.get("add_new_on_main"):
            lines += [f"`{status['add_new_on_main']}` takes them in.", ""]
        lines += [f"- {s}" for s in status["new_on_main"]]
    for target, info in status["targets"].items():
        state = ("reached" if info["reached"] else f"paused, it {info['paused']}" if isinstance(info["paused"], str) else "paused" if info["paused"]
                 else f"not reached, it {info['outside']['text']}" if info.get("outside") else "not reached")
        holding = [f"{q['slug']} ({q['waits']})" for q in status["queue"] if q["target"] == target and q["waits"] != "next free slot"]
        lines += ["", f"Target {target}: {state}." + (f" Held up by: {'; '.join(holding)}." if holding and not info["reached"] else "")]
    if escalations:
        lines += ["", f"Escalations: {escalations[0]}"]
    if status["blocking_questions"]:
        lines += ["", "## Questions holding up work"]
        lines += [f"- {b['slug']}: {b['title']} (blocks {', '.join(b['blocks'])}; {b['downstream']} tasks behind)" for b in status["blocking_questions"]]
    if status["raised_questions"]:
        lines += ["", "## Questions raised during the run"]
        lines += [f"- {q['slug']}: {q['title']} (blocks {', '.join(q['blocks']) or 'nothing'})" for q in status["raised_questions"]]
    return "\n".join(lines) + "\n"

RUN_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def is_going(state):
    return not state.get("finished") and alive(state.get("pid"))


def run_having(runs, slug, but=None):
    """The run on this machine, other than `but`, with the newest record of the task (`had_since`): (name, state, its task,
    whether it is going); None when none has it or that run let it go (merged, left to the user). A run that took a PR
    over is newer than the run it took it from, which never learns of that and still lists the task as it held it, even
    while it is going. A run started again keeps a PR it left in `left` until it takes it on. A run that gave the task up
    as taken by another doesn't count: its state may be saved after the one that took it. `runs`: `Store.sibling_runs`'."""
    newest = newest_record(runs, slug, but)
    return newest if newest and not is_let_go(newest[2]) else None


def is_stopped(t):
    """Whether a run's record of a task is of one its stop left in flight, for any run over it to take on."""
    return (t.get("final") or {}).get("state") == "stopped"


def is_let_go(t):
    return bool(t.get("final")) and not is_stopped(t)


def stopped_before_pr(found):
    """Whether `found` (`run_having`'s) is a task its run's stop left before its PR was opened: it goes on from its branch."""
    return bool(found) and is_stopped(found[2]) and not found[2].get("pr")


def newest_record(runs, slug, but=None):
    """`run_having`'s pick, also when that run let the task go."""
    found = []
    for i, (name, state) in enumerate(runs):
        if name == but and name is not None:
            continue
        t = (state.get("tasks") or {}).get(slug)
        if not t and slug in (state.get("take_on") or []):
            t = (state.get("left") or {}).get(slug)
        has = bool(t)
        if not t:
            t = (state.get("earlier") or {}).get(slug)  # not this start's: let go by the run's earlier one, or stopped and someone's since
        if not t or (t.get("final") or {}).get("state") == "taken":
            continue
        going = has and is_going(state) and not is_let_go(t)  # a run still stopping has its tasks: it may have a merge to withdraw
        found.append(((had_since(t), going, i), (name, state, t, going)))
    return max(found, key=lambda f: f[0])[1] if found else None


def resume_hint(runs, name, state):
    if name:
        return f"`sdd orchestrate start --detach --run {name}` resumes it"
    settings = state.get("settings") or {}
    new = free_name(runs, (settings.get("targets") or settings.get("slugs") or ["all"])[0])
    files = " ".join(n for n, is_dir in runs.entries() if n == "agents" or not is_dir)
    return (f"its state is directly in {runs.base}, from before runs had names: `cd {runs.base} && mkdir {new} && mv {files} {new}/`, "
            f"then `sdd orchestrate start --detach --run {new}` resumes it")



def free_name(runs, stem):
    taken = {n for n, _ in runs.entries()}
    name, n = stem, 2
    while name in taken:
        name, n = f"{stem}-{n}", n + 1
    return name


def redo_of(agent):
    """What `advance` starts an agent's step again from."""
    return {k: agent.get(k) for k in ("role", "prompt", "cwd", "model", "round", "resume", "carried", "prompt_only", "step", "cut_short")}


def local_time(at):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))


def duration(seconds):
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


def no_single_pr(prs):
    return f"it has several open PRs (#{', #'.join(prs)})" if prs else "it has no open PR"


def describe_holder(holder):
    """A lock's `<host>:<run>` as words."""
    host_name, _, run_name = holder.rpartition(":")
    return f"run {run_name} on {host_name}" if run_name else "another run"


def run_id(name):
    """How a lock and a claim name a run: `<host>:<run>`."""
    return f"{socket.gethostname()}:{name}"


def claim_run(claimed):
    """The `<host>:<run>` a task's `claimed:` stamp names (`sdd start` run by a run's agent), or None."""
    m = re.search(r" run=(\S+)$", claimed or "")
    return m.group(1) if m else None


def claimed_field(text):
    """The `claimed:` stamp in a task file's text, or None."""
    m = re.search(r"^claimed: (.*)$", text, re.M)
    return m.group(1).strip() if m else None



NO_STATE = "no state on this machine"
FINAL_WORDS = {"user": "left it to you", "closed": "left it to you, who closed its PR", "merged": "merged it", "dropped": "dropped it",
               "taken": "gave it up to another run", "stopped": "left it for the next run"}
LEFT_TO_USER = ("user", "closed")  # a PR the user closed stays theirs, as one left to them: the run doesn't take it back by itself


def claim_verdict(runs, slug, holder):
    """Whether anyone works on a task in progress that the run `holder` (`<host>:<run>`, None for no run) has, from that run's
    state on this machine (`runs`, `Store.sibling_runs`'): (verdict, why, the question that run holds the task on). A report for whoever reads it: who takes
    a task on is still decided by its lock and its claim (adr: 2026-11-25-runs-share-a-repo-through-git)."""
    if not holder:
        return "outside a run", "claimed outside a run", None
    host_name, _, name = holder.rpartition(":")
    if host_name != socket.gethostname():
        return "unknown", "can't check from here", None
    state = dict(runs).get(name) if RUN_NAME_RE.match(name) else None
    t =((state or {}).get("tasks") or {}).get(slug)
    left = slug in ((state or {}).get("left") or {}) or slug in ((state or {}).get("take_on") or [])
    # The run started again since: its earlier start's record says what became of the task.
    earlier = None if t is not None or left else ((state or {}).get("earlier") or {}).get(slug)
    if t is None and not left and earlier is None:
        return "orphaned", NO_STATE, None
    record = earlier if earlier is not None else t or {}
    held = record.get("held")
    final = record.get("final")
    did = FINAL_WORDS.get(final.get("state"), "let it go") if final else None
    who = "its earlier start " if earlier else ""
    # What the run did with the task outlives the run: a PR it left to the user waits on them after it ended too.
    after = f", after {who or 'it '}{did}" if did else ""
    if state.get("finished"):
        return "orphaned", "ended" + after, held
    if not alive(state.get("pid")):
        return "orphaned", "driver not running" + after, held
    if t is None and earlier is None:
        return "orphaned", "going, and takes its PR on once nothing holds it", None
    if did:
        return "orphaned", f"going, but {who}{did}", None
    if held:
        return "orphaned", f"going, but holds it on question {held}", held
    return "running", "running", None


def orphan_hint(runs, slug, orphan, lock=None):
    """The command that takes an orphaned task (`claim_verdict`) on in its state, as `add`, `start` and `rework` would find it,
    or None when the run that has it goes on with it by itself. `runs`: the repo's `Runs`. `orphan`: its row in
    `sdd orchestrate claims`. `lock`: who holds the lock of its PR."""
    states, pr, q = runs.states(), orphan["pr"], orphan["question"]
    release = f"`sdd release {slug}` puts it back for a run to take: it has no PR to go on with"
    back = (f"`sdd orchestrate rework {slug} -m \"<finding>\"` sends PR #{pr} back with what to fix, or "
            f"`sdd orchestrate add {slug}` takes it on as it stands, in a run that is going")
    if orphan["why"] == NO_STATE:  # maybe another clone's, so nothing here takes its lock or its claim over
        free = f"`git push {REMOTE} :{OWNER_REFS}{slug}` frees its lock, then " if lock and pr else ""
        return f"if that run is gone, {free}{back if pr else release}"
    name, state, t, going = newest_record(states, slug) or (None, {}, {}, False)
    final = (t.get("final") or {}).get("state")
    if final == "merged":
        return f"`sdd done {slug}` finishes it: its PR is merged"
    if final == "dropped" and not pr:
        return (f"`sdd orchestrate add {slug}` in a run that is going, or `sdd orchestrate start --detach {slug}` for a new one, prints what "
                "taking it back would override and changes nothing; its `--force` takes it back, once the user agrees to that")
    if final == "user" and pr:
        return f"yours to merge, or {back}"
    if is_let_go(t):
        return back if pr else release
    if going:
        # A task its earlier start left with no PR, which it waits to take on, is the only one it doesn't go on with.
        waits = slug not in (state.get("tasks") or {}) and not stopped_before_pr((name, state, t, going))
        return release if waits and not (pr or q or final) else None
    if state and not state.get("finished"):
        return f"run {name or '(unnamed)'} still has it: {resume_hint(runs, name, state)}"
    if state and (pr or (final and not t.get("pr"))):
        return (f"`sdd orchestrate start --detach {slug}` takes {f'PR #{pr}' if pr else 'it'} on{f' once question {q} is answered' if q else ''}, "
                f"and so does `sdd orchestrate add {slug}` in a run that is going")
    return back if pr else release


def left_unfinished(state, named=()):
    """The tasks an ended run left unfinished, by slug, with its record of each: held or in flight at its end, or
    waiting to be taken on (`take_on`), with the record of the earlier start that left it. With them, those it left to
    the user that the new start names (`named`), its earlier starts' included, as records still in flight: the PR is the
    run's again (`Driver.start` checks its claim and lock)."""
    tasks, earlier = state.get("tasks") or {}, state.get("left") or {}
    left = {s: earlier.get(s) or {} for s in state.get("take_on", [])}
    left.update({s: t for s, t in tasks.items() if not is_let_go(t)})
    gone = {**(state.get("earlier") or {}), **tasks}
    left.update({s: {**t, "final": None, "left_to_user": True} for s, t in gone.items() if s in named and (t.get("final") or {}).get("state") in LEFT_TO_USER})
    return left


def let_go(state):
    """An ended run's records of the tasks it dropped or left to the user, by slug, with its earlier starts': whoever takes
    such a PR on later needs what no agent applied (`Driver.unapplied`), and the run started again replaces the state that has it."""
    tasks = state.get("tasks") or {}
    return {**{s: t for s, t in (state.get("let_go") or {}).items() if s not in tasks},
            **{s: t for s, t in tasks.items() if (t.get("final") or {}).get("state") in ("dropped", *LEFT_TO_USER)}}


def earlier_starts(state):
    """The tasks an ended run let go (left to the user, dropped, merged, taken), with its record of each, and those its
    own earlier starts let go: a start that replaces the run's state keeps what the run did with each."""
    gone = dict(state.get("earlier") or {})
    gone.update({s: t for s, t in (state.get("tasks") or {}).items() if t.get("final")})
    return gone


def had_since(task):
    """When a run's record of a task began: it took the PR on, or started the task. 0 for no record (an added task)."""
    return task.get("taken_at") or task.get("started") or 0


def every_task(state):
    """Whether the run was started over every task: neither tasks nor targets named."""
    settings = state.get("settings")
    return bool(settings) and not settings.get("slugs") and not state.get("targets") and state.get("allowed") is not None


def left_by_ended_run(runs, slug, but=None):
    """The run on this machine that left the task in progress when it ended or its driver stopped, as `run_having`
    gives it; a task whose run is dead belongs to no run."""
    found = run_having(runs, slug, but)
    return found if found and not found[3] else None


WAIT_ENDED, WAIT_NEEDS_YOU, WAIT_DRIVER_GONE = 0, 3, 4
STARTING_SECONDS = 60  # a detached start leaves the run without a pid until its child resumes it


def watch(store, since, sleep=time.sleep, clock=time.time, is_alive=alive):
    """Waits until the run needs someone: a blocking notice after `since`, the run's end, or its driver gone
    without ending it. Without `since`, from now, but for the last alert of a run blocked now: one blocked from its start
    alerts seconds after it, before a session that reports the start gets to `wait`. Returns (exit code, lines to print),
    the lines ending with what to run next."""
    name = store.name
    without_pid = None
    if since is None:
        blocked = (store.read("run.json") or {}).get("blocked")
        since = blocked["alerted"] - 0.001 if blocked else clock()
    while True:
        run = store.read("run.json") or {}
        notices = [n for n in run.get("notices", []) if n.get("blocking") and n["at"] > since]
        lines = [f"- {describe_notice(run, n)}" for n in notices]
        last = max([since] + [n["at"] for n in run.get("notices", [])])
        rearm = f"next: sdd orchestrate wait --run {name} --since {last}"
        if run.get("finished"):
            return WAIT_ENDED, [f"run {name} {run['finished']['how']}", *lines, f"report: sdd orchestrate report --run {name}"]
        if notices:
            return WAIT_NEEDS_YOU, [f"run {name} needs you:", *lines, rearm]
        pid = run.get("pid")
        if pid is None:
            without_pid = clock() if without_pid is None else without_pid
            gone = clock() - without_pid > STARTING_SECONDS
        else:
            without_pid, gone = None, not is_alive(pid)
        # The driver writes the run's end before it exits: read once more, so an ending isn't taken for a crash.
        if gone and not (store.read("run.json") or {}).get("finished"):
            log, text = os.path.join(store.dir, "driver.log"), store.read_text("driver.log")
            tail = text.splitlines()[-20:] if text is not None else ["(no driver.log)"]
            return WAIT_DRIVER_GONE, [f"run {name}: its driver isn't running and the run didn't end. Last lines of {log}:",
                                      *[f"  {t}" for t in tail], f"resume: sdd orchestrate start --detach --run {name}", rearm]
        if not gone:
            sleep(POLL_SECONDS)


def describe_notice(run, n):
    t = run.get("tasks", {}).get(n.get("slug") or "", {})
    pr = t.get("pr")
    return n["text"] + (f" (PR #{pr})" if pr and f"#{pr}" not in n["text"] else "")


