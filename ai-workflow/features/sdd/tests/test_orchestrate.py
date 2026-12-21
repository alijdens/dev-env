"""Drives `sdd-orchestrate` against a repo, its bare remote and a hosting service, on the swappable backend
(adr: 2026-12-17-ports-and-dst-for-sdd-testing): all in memory by default, real git and files under `--real-vcs`.

The driver is tested in process: agents are a fake runner whose scripted behaviours do what a
worker or reviewer would (commit, push, open a PR, post a marker comment) and end with a
`key=value` handback; the hosting service is a `FakeHost` that merges PRs into the remote, at once
or once the test lets a requested merge land; the clock is fake, so stalls and
refreshes need no real waiting. `sdd` itself runs for real, in this process.
"""
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from sdd import orchestrate as so  # noqa: E402
from sdd import orchestrate_cli as cli  # noqa: E402
from sdd.cli import invoke  # noqa: E402
from sdd.errors import Error  # noqa: E402
from sdd.ports import VcsError  # noqa: E402

BIN = Path(__file__).resolve().parents[1] / "bin"
B = None  # the test's backend, which `world` sets, its `hosted` the world's host


def sdd(*args, cwd):
    r = invoke(args, cwd=str(cwd), vcs=B.vcs(B.root), host=B.hosted)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def vcs(path):
    """git at `path`: the repo or worktree there."""
    return B.vcs(str(path))


def sha(path, rev="HEAD"):
    return vcs(path).rev_parse(rev)


def shown(path, rev, file):
    """`git show <rev>:<file>`, stripped."""
    return vcs(path).read_file(file, rev=rev).strip()


def subject(path, rev="HEAD"):
    return vcs(path).log(rev, fmt="%s", limit=1)[0]


def commit(path, message):
    """`git add -A && git commit`: the worktree's changes, committed."""
    return vcs(path).commit_all(message, ".")


def pull(path):
    """`git pull --ff-only` of origin/main."""
    v = vcs(path)
    v.fetch("origin")
    v.merge_ff_only("refs/remotes/origin/main")


def branch_off_main(path, slug):
    """`git fetch origin && git checkout -b <slug> origin/main`."""
    v = vcs(path)
    v.fetch("origin")
    v.switch_create(slug, "refs/remotes/origin/main")


def commit_aside(path, message):
    """`git commit --allow-empty`: a commit of a file nothing else touches."""
    (B.path(path) / "aside.txt").append_text(message + "\n")
    return commit(path, message)


def push_head(path):
    """`git push origin HEAD`: the branch checked out, to its namesake."""
    v = vcs(path)
    v.push("origin", f"HEAD:refs/heads/{v.symbolic_ref('HEAD')}")


def branch_exists(path, name):
    return vcs(path).rev_parse(f"refs/heads/{name}", check=False) is not None


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class Pings:
    def __init__(self):
        self.sent = []

    def ping(self, text):
        self.sent.append(text)


class Call:
    def __init__(self, role, prompt, cwd, model, session, resume):
        self.role, self.prompt, self.cwd, self.model, self.session, self.resume = role, prompt, cwd, model, session, resume


def role_of(prompt):
    if prompt.startswith("You decide the disputed"):
        return "judge"
    if prompt.startswith("A step of an orchestrated run failed"):
        return "triage"
    if "The final fix" in prompt:
        return "final-fix"
    for role, name in (("worker", "role-worker.md"), ("rereview", "role-rereview.md"), ("review", "role-review.md"), ("fix", "role-fix.md")):
        if name in prompt:
            return role
    raise AssertionError(f"unknown prompt: {prompt}")


def ended(report):
    """The final event of an agent that ends with `report`."""
    return {"type": "result", "result": report}


WEEKLY = "You've hit your weekly limit · resets 3am (America/Argentina/Buenos_Aires)"


def on_limit(resets_at=None, said=None):
    """The last events of an agent the account's usage limit ended, as Claude Code logged them on 2026-12-19; `said`: the
    agent's last message before it."""
    info = {"status": "rejected", "rateLimitType": "seven_day", **({"resetsAt": resets_at} if resets_at else {})}
    return [*([{"type": "assistant", "message": {"content": [{"type": "text", "text": said}]}}] if said else []),
            {"type": "rate_limit_event", "rate_limit_info": info},
            {"type": "assistant", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": WEEKLY}]}},
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "api_error": "usage_limit_reached",
             "terminal_reason": "api_error", "result": WEEKLY}]


def log_lines(events):
    return "".join(json.dumps(e) + "\n" for e in events)


class Runner:
    """Runs each agent's scripted behaviour at once; a behaviour returning None leaves no report, and one returning a list
    ends its log with those events. The logs are the
    backend's, where the run's `Store` reads them."""

    def __init__(self, backend):
        self.backend = backend
        self.behaviours = {}
        self.calls = []
        self.running = set()
        self.with_command = set()
        self.stopped = []
        self.sessions = {}

    def start(self, prompt, cwd, log, model=None, session=None, resume=None):
        call = Call(role_of(prompt), prompt, cwd, model, session or resume, resume)
        self.calls.append(call)
        pid = 1000 + len(self.calls)
        self.sessions[call.session] = pid
        behaviour = self.behaviours[call.role]
        text = behaviour(call) if callable(behaviour) else behaviour.pop(0)(call)
        if text == "RUNNING":
            self.running.add(pid)
        elif text is not None:
            self.backend.append_log(log, log_lines([{"type": "system", "subtype": "init"}, *(text if isinstance(text, list) else [ended(text)])]))
        return pid

    def find(self, session):
        pid = self.sessions.get(session)
        return pid if pid in self.running else None

    def alive(self, pid):
        return pid in self.running

    def busy(self, pid):
        return pid in self.with_command

    def stop(self, pid):
        self.stopped.append(pid)
        self.running.discard(pid)

    def roles(self):
        return [c.role for c in self.calls]

    def result(self, log):
        return so.final_result(self.backend.read_log(log))

    def usage_limit(self, log):
        return so.usage_limit(self.backend.read_log(log))


def number(pr):
    return str(pr).rstrip("/").rsplit("/", 1)[-1]


class Host:
    """The world's `FakeHost` as the driver and `sdd` reach it: each try of a call recorded as `[verb, *args]` (the
    verb dashed, as `gh` was called), and what a test makes the host do on its own: `wait` (a merge asked for waits for
    the test's `World.land`), `found` (what a PR search finds, by branch), `failing` (the check that fails on a PR, by
    number, from when it is open), `fail_fetches` (the fetches after the next merge that lose a ref lock to another one)."""

    def __init__(self, world, inner):
        self.world, self.inner = world, inner
        self.calls, self.wait, self.found, self.failing, self.fail_fetches = [], False, {}, {}, 0

    def _call(self, verb, recorded, *args):
        before = len(self.inner.calls)
        try:
            return getattr(self.inner, verb)(*args)
        finally:
            self.calls += [[verb.replace("_", "-"), *recorded] for _ in self.inner.calls[before:]]

    def apply_checks(self):
        for n, check in self.failing.items():
            if n in self.inner.prs:
                self.inner.check(n, check, "failure")

    def pr_create(self, base, head, title, body):
        url = self._call("pr_create", [head], base, head, title, body)
        self.apply_checks()
        return url

    def pr_find(self, branch, *which):
        found = self._call("pr_find", [branch, *which], branch, *which)
        return self.found.get(branch, found)

    def pr_body(self, pr):
        return self._call("pr_body", [number(pr)], pr)

    def pr_state(self, pr):
        return self._call("pr_state", [number(pr)], pr)

    def pr_merge(self, pr, head=None):
        p = self.inner.prs.get(int(number(pr)))
        if p is None or not self.wait:
            landed = self._call("pr_merge", [number(pr), *([head] if head else [])], pr, head)
            if p is not None and p["state"] == "merged" and self.fail_fetches:
                self.world.backend.world.lose_locks(self.fail_fetches)
                self.fail_fetches = 0
            return landed
        # As GitHub takes an auto-merge on a PR whose checks failed: it waits.
        checks, p["checks"] = p["checks"], {}
        self.inner.hold(pr)
        try:
            return self._call("pr_merge", [number(pr), *([head] if head else [])], pr, head)
        finally:
            p["checks"] = checks
            self.inner.hold(pr, False)

    def pr_cancel_merge(self, pr):
        return self._call("pr_cancel_merge", [number(pr)], pr)

    def pr_ready(self, pr):
        return self._call("pr_ready", [number(pr)], pr)

    def pr_approve(self, pr):
        return self._call("pr_approve", [number(pr)], pr)

    def comment_post(self, pr, body):
        return self._call("comment_post", [number(pr)], pr, body)

    def comment_list(self, pr):
        return self._call("comment_list", [number(pr)], pr)

    def comment_get(self, pr, comment_id):
        return self._call("comment_get", [number(pr), str(comment_id)], pr, comment_id)


class World:
    """A repo with sdd set up, its bare remote, a planner's clone that changes main as other sessions do, the host, and
    the run's agents, clock and pings: on a `Backend`, so in memory as on disk. The DST harness builds one with its own
    clock and runner. `data` is the data root in the repo."""

    def __init__(self, backend, clock=None, runner=None, data="docs"):
        self.backend = b = backend
        self.data = data
        self.tmp = b.path()
        remote = b.init(os.path.join(b.root, "remote.git"), bare=True)
        repo = b.init(os.path.join(b.root, "repo"))
        self.fake = b.host(remote, auto_merge=True)
        self.fake.next_comment = 501
        self.host = b.hosted = Host(self, self.fake)
        self.repo, self.remote, self.planner = self.tmp / "repo", self.tmp / "remote.git", self.tmp / "planner"
        sdd("init", data, cwd=self.repo)
        repo.commit_all("set up", ".")
        b.add_remote(repo, remote)
        repo.push("origin", "HEAD:refs/heads/main")
        repo.fetch("origin")
        b.clone(remote, self.planner.path)
        self.runner = runner or Runner(b)
        self.pings = Pings()
        self.clock = clock or Clock()
        self.slept = []
        self.on_sleep = None
        if runner is None:
            self.runner.behaviours.update(worker=self.open_pr, review=self.review(), rereview=self.review())

    def at(self, path):
        return self.backend.path(str(path))

    # --- main, as other sessions change it ---

    def on_main(self, fn, message="plan"):
        pull(self.planner)
        fn(self.planner)
        commit(self.planner, message)
        self.planner.vcs.push("origin", "HEAD:refs/heads/main")

    def plan(self, *tasks):
        def add(p):
            for slug, *extra in tasks:
                sdd("new", slug, "--title", slug.upper(), *extra, cwd=p)
        self.on_main(add)

    # --- the host ---

    def host_calls(self, verb):
        return [c for c in self.host.calls if c[0] == verb]

    def merged(self):
        """The PRs merged, in the order they landed."""
        return self.fake.landed

    def requested(self):
        """The PRs whose merge waits."""
        return [n for n, p in sorted(self.fake.prs.items()) if p["state"] == "open" and p["auto"]]

    def comments(self, number):
        return self.fake.prs[int(number)]["comments"]

    def comment(self, number, body):
        return self.fake.comment_post(number, body)

    def fail(self, number, check):
        """A required check of PR `number`, once it is open, fails; `passes` undoes it."""
        self.host.failing[number] = check
        self.host.apply_checks()

    def passes(self, number):
        self.host.failing.pop(number, None)
        if number in self.fake.prs:
            self.fake.prs[number]["checks"].clear()

    def land(self, number):
        self.fake.land(number)

    # --- the remote, as git there changes it ---

    def set_remote_ref(self, ref, sha):
        vcs(self.remote).update_ref(ref, sha)

    def delete_remote_ref(self, ref):
        vcs(self.repo).push(str(self.remote), f":{ref}", retry=False)

    # --- agents ---

    def open_pr(self, call, held=None):
        """A worker: claims the task on main, builds it on its branch, opens the PR."""
        self.claim_and_branch(call)
        return self.push_pr(call, held)

    def claim_and_branch(self, call):
        """A worker's first half: claims the task on main and branches from main, as `sdd start --branch` does."""
        slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
        self.on_main(lambda p: (p / f"{self.data}/tasks/todo/{slug}.md").rename(p / f"{self.data}/tasks/in-progress/{slug}.md"), f"claim {slug}")
        branch_off_main(call.cwd, slug)

    def ends(self, agent, report):
        """A running agent ends with `report` in its log, or with those events."""
        self.backend.append_log(agent["log"], log_lines(report if isinstance(report, list) else [ended(report)]))
        self.runner.running.discard(agent["pid"])

    def runs_on(self, call):
        """A worker that claimed and branched and is still at work: `finish_running_worker` ends it."""
        self.claim_and_branch(call)
        return "RUNNING"

    def push_pr(self, call, held=None):
        """A worker's second half: builds the task on its branch, pushes it and opens the PR."""
        slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
        wt = self.at(call.cwd)
        (wt / f"{slug}.txt").write_text(f"{slug}\n")
        (wt / f"{self.data}/tasks/in-progress/{slug}.md").rename(wt / f"{self.data}/tasks/done/2026-01-01/{slug}.md")
        commit(wt, f"build {slug}")
        wt.vcs.push("origin", f"HEAD:refs/heads/{slug}")
        url = self.fake.pr_create("main", slug, slug.upper(), "")
        self.host.apply_checks()
        return f"pr=https://github.com/o/r/pull/{number(url)}\nchecks={sha(wt)}" + (f"\nheld={held}" if held else "")

    def review(self, findings="0/0/0/0", risk="low", extra="", areas=""):
        """A reviewer; `areas=None` leaves the field out of its marker, as a review from before markers had it."""
        def reviewer(call):
            number = int(call.prompt.split("PR ", 1)[1].split(",", 1)[0])
            rnd = int(call.prompt.split("round: ", 1)[1].split(",", 1)[0].rstrip("."))
            named = "" if areas is None else f" areas={areas}"
            cid = self.comment(number, f"<!-- sdd-review pr={number} round={rnd} commit={sha(call.cwd)} findings={findings} risk={risk}{named} -->\n\nReview.")
            return f"review={cid}\nrisk={risk} floor=low residual={risk}\nfindings={findings}" + extra
        return reviewer

    def fix(self, extra="", path="fix.txt", unfixed=None):
        """A fix worker appending to `path`; `unfixed` is the count a final fix's decisions carry."""
        def fixer(call):
            number = int(call.prompt.split("PR ", 1)[1].split(",", 1)[0])
            rnd = int(call.prompt.split("round: ", 1)[1].split(",", 1)[0].rstrip("."))
            (self.at(call.cwd) / path).append_text(f"round {rnd}\n")
            commit(call.cwd, f"fix round {rnd}")
            push_head(call.cwd)
            head = vcs(call.cwd).rev_parse("HEAD")
            reviews = [c for c in self.comments(number) if c["body"].startswith("<!-- sdd-review")]
            if not reviews:
                return f"checks={head}" + extra
            source = " source=prompt" if "A finding that comes in the prompt" in call.prompt else ""
            source += "" if unfixed is None else f" unfixed={unfixed}"
            cid = self.comment(number, f"<!-- sdd-decisions pr={number} round={rnd} review={reviews[-1]['id']} commit={head}{source} -->\n\nDone.")
            return f"checks={head}\ndecisions={cid}" + extra
        return fixer

    # --- the driver ---

    def driver(self, run="state", outside_ok=False, left=None, let_go=None, **settings):
        d = self.make_driver(run)
        defaults = {"targets": [], "slugs": [], "concurrency": 1, "merge": "all", "approve": True, "budget": None, "replan_limit": 3,
                    "models": dict(so.DEFAULT_MODELS), "review_areas": []}
        d.start({**defaults, **settings}, left=left, outside_ok=outside_ok, let_go=let_go)
        return d

    def make_driver(self, run="state"):
        return so.Driver(str(self.repo), self.store(run), runner=self.runner, notifier=self.pings, clock=self.clock, sleep=self.sleep,
                         vcs=vcs(self.repo), host=self.host)

    def store(self, run="state"):
        return self.backend.store(os.path.join(self.backend.root, run))

    def runs(self, base=""):
        """The runs whose stores `store` makes, under `base`."""
        return self.backend.runs(os.path.join(self.backend.root, base))

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.clock.t += seconds
        if self.on_sleep:
            self.on_sleep()

    def cut_remote(self):
        vcs(self.repo).set_local_config("remote.origin.url", (self.tmp / "away.git").path)

    def restore_remote(self):
        vcs(self.repo).set_local_config("remote.origin.url", self.remote.path)

    def drive(self, d, ticks=60, step=so.REFRESH_SECONDS + 1):
        """Ticks the run until it ends, or until it blocks after this call: nothing of its own can move any more."""
        start = self.clock.t
        for _ in range(ticks):
            if d.tick():
                return d
            if d.run.get("blocked") and d.run["blocked"]["since"] >= start:
                return d
            self.clock.t += step
        raise AssertionError(f"the run neither ended nor blocked; agents so far: {self.runner.roles()}")

    def drive_and_stop(self, d):
        """An ended run: driven as far as it gets, then stopped by the user unless all its tasks were done."""
        if not self.drive(d).run["finished"]:
            d.store.update_control(lambda c: c.update(stop=True))
            assert d.tick() and d.run["finished"]["how"] == "stopped"
        return d

    def until_blocked(self, d, ticks=60, step=so.REFRESH_SECONDS + 1):
        """Ticks a run that must not end until it is blocked."""
        for _ in range(ticks):
            assert not d.tick(), "the run ended"
            if d.run.get("blocked"):
                return d
            self.clock.t += step
        raise AssertionError(f"the run didn't block; agents so far: {self.runner.roles()}")

    def tick_until(self, d, until, step=so.REFRESH_SECONDS + 1):
        """Ticks a run that must not end until the clock reaches `until`."""
        while self.clock.t < until:
            assert not d.tick(), "the run ended"
            self.clock.t += step

    def finish_on_main(self, slug):
        """Another run or session's task done on main."""
        def done(p):
            next((p / "docs/tasks").glob(f"*/{slug}.md")).rename(p / f"docs/tasks/done/2026-01-01/{slug}.md")
        self.on_main(done, f"done {slug}")

    def final(self, d):
        return {slug: t["final"]["state"] if t["final"] else None for slug, t in d.run["tasks"].items()}


class Ports(cli.Ports):
    """The `sdd orchestrate` commands on the world: run in its repo, on its backend and host."""

    def __init__(self, world):
        self.world = world

    def cwd(self):
        return self.world.repo.path

    def vcs(self, path):
        return vcs(path)

    def runs(self, base):
        return self.world.backend.runs(base)

    def host(self, vcs):
        return self.world.host

    def driver(self, repo, store, **kw):
        return so.Driver(repo, store, vcs=vcs(repo), host=self.world.host, **kw)


@pytest.fixture
def world(request, backend, monkeypatch):
    global B
    B = backend
    monkeypatch.setenv("SDD_RETRY_SECONDS", "0")  # two tries a call, which the outages below count on
    w = World(backend, data=getattr(request, "param", "docs"))
    monkeypatch.setattr(cli, "PORTS", Ports(w))
    Vcs, deletes = type(vcs(w.repo)), type(vcs(w.repo)).delete_remote_branch

    def delete_remote_branch(self, remote, branch):
        deletes(self, remote, branch)
        w.fake.pr_find_quietly(branch)  # GitHub closes the branch's PR at once, before it can be pushed again

    monkeypatch.setattr(Vcs, "delete_remote_branch", delete_remote_branch)
    return w


under_a_directory_or_at_the_top = pytest.mark.parametrize("world", ["docs", "."], indirect=True)


def test_a_task_goes_from_its_worker_through_review_to_merge_and_frees_its_dependent(world):
    world.plan(("a",), ("b", "--after", "a"))
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "worker", "review"]
    first, review = world.runner.calls[:2]
    wt = os.path.join(d.wt_root, "a")
    assert first.prompt == f"Follow {d.docs}/role-worker.md. Task a, worktree {wt}."
    assert os.path.isfile(os.path.join(so.docs_dir(), "role-worker.md"))
    assert review.prompt.startswith(f"Follow {d.docs}/role-review.md. Task a, PR 1, round: 1, checks: ")
    assert world.host_calls("pr-ready") == [["pr-ready", "1"], ["pr-ready", "2"]]
    assert world.host_calls("pr-approve") == [["pr-approve", "1"], ["pr-approve", "2"]]
    assert world.host_calls("pr-merge")[0] == ["pr-merge", "1", sha(world.remote, "refs/heads/a")]
    assert world.merged() == [1, 2]
    assert world.final(d) == {"a": "merged", "b": "merged"}
    assert not world.at(wt).exists()
    assert d.run["finished"]["how"] == "done"
    report = d.store.read_text("report.md")
    assert "| a | #1 | low | merged: PR #1 merged at risk low |" in report


def test_findings_go_to_a_fresh_fix_worker_and_then_a_re_review_of_the_fixes(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/1/0", risk="medium"), fix=world.fix())
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "fix", "rereview"]
    worker, review, fix, rereview = world.runner.calls
    assert fix.session != worker.session and fix.resume is None
    assert "role-fix.md. Task a" in fix.prompt and "PR 1, round: 1, reviews: 501." in fix.prompt
    assert "role-rereview.md. Task a, PR 1, round: 2" in rereview.prompt and ", range: " in rereview.prompt
    assert "probes=" not in fix.prompt and rereview.prompt.endswith("\nprobes=in-place")  # what a worker left uncommitted isn't the driver's to reset
    assert world.final(d) == {"a": "merged"}


def test_a_round_of_lows_goes_back_to_the_last_worker_and_a_small_fix_lands_without_a_re_review(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/0/2", risk="low"), **{"final-fix": world.fix(path="a.txt", unfixed=0)})
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "final-fix"]
    assert world.runner.calls[2].resume == world.runner.calls[0].session
    assert world.final(d) == {"a": "merged"}
    assert [line for line in d.run["tasks"]["a"]["report"] if line.startswith("final_fix=")] == [
        f"final_fix=round 1, review comment 501, commits {sha(world.remote, 'a~1')}..{sha(world.remote, 'a')}: "
        "landed without a re-review"]


@pytest.mark.parametrize("pusher", ["the fix agent", "someone else"])
def test_a_commit_pushed_past_the_approved_one_is_not_merged_without_a_review(world, tmp_path, pusher):
    world.plan(("a",))
    fix = world.fix(path="a.txt", unfixed=0)

    def fix_then_push_more(call):
        text = fix(call)
        if pusher == "someone else":
            push_by_someone_else(world, tmp_path)
        else:
            (world.at(call.cwd) / "more.txt").write_text("unreviewed\n")
            commit(call.cwd, "after the decisions")
            push_head(call.cwd)
        return text

    world.runner.behaviours.update(review=world.review("0/0/0/1", risk="low"), rereview=world.review(), **{"final-fix": fix_then_push_more})
    d = world.driver()
    world.drive(d)
    if pusher == "someone else":
        assert world.host_calls("pr-merge") == [] and world.final(d) == {"a": "user"}
        assert d.run["tasks"]["a"]["final"]["reason"].startswith("the branch moved past the approved commit ")
    else:
        assert world.merged() == [1] and world.runner.roles()[-1] == "rereview"


def push_by_someone_else(world, tmp_path):
    theirs = str(tmp_path / "theirs")
    v = vcs(world.repo)
    v.fetch("origin")
    v.worktree_add(theirs, "refs/remotes/origin/a")
    commit_aside(theirs, "by someone else")
    vcs(theirs).push("origin", "HEAD:refs/heads/a")


@pytest.mark.parametrize("case", ["retaken", "retaken twice", "taken on", "after a final fix", "someone else pushed first",
                                  "someone else pushed meanwhile", "someone else's commit taken in"])
def test_commits_a_retake_pushes_past_the_approval_are_reviewed_and_merged_unless_someone_else_pushed_too(world, tmp_path, case):
    world.plan(("a",))

    def retake(report):
        def worker(call):
            number = world.fake.pr_find_quietly("a")[0]
            move_on_main(world, "a", "todo", "in-progress")
            if case == "someone else's commit taken in":
                push_by_someone_else(world, tmp_path)
                vcs(call.cwd).fetch("origin")
                vcs(call.cwd).merge_ff_only("refs/remotes/origin/a")
            commit_aside(call.cwd, "by the retake")
            push_head(call.cwd)
            return report or f"pr=https://github.com/o/r/pull/{number}\nchecks={sha(call.cwd)}"
        return worker

    def resumes_without_a_commit(call):
        move_on_main(world, "a", "todo", "in-progress")
        if case == "someone else pushed meanwhile":
            push_by_someone_else(world, tmp_path)
        return f"pr=https://github.com/o/r/pull/1\nchecks={sha(call.cwd)}"

    again = {"retaken": [retake(None)], "after a final fix": [retake(None)], "someone else pushed first": [retake(None)],
             "retaken twice": [retake("stopped=it gave up"), resumes_without_a_commit], "taken on": [retake("stopped=it gave up")],
             "someone else pushed meanwhile": [resumes_without_a_commit], "someone else's commit taken in": [retake(None)]}
    findings = "0/0/0/1" if case == "after a final fix" else "0/0/0/0"
    world.runner.behaviours.update(worker=[world.open_pr, *again[case]], review=world.review(findings), rereview=world.review(),
                                   **{"final-fix": world.fix(path="a.txt", unfixed=0)})
    d = world.driver(merge="none")
    world.drive(d)
    assert world.final(d) == {"a": "user"}  # approved, and the policy merges nothing yet
    d.run["settings"]["merge"] = "all"

    def drive_on():
        world.clock.t += so.REFRESH_SECONDS + 1  # the next tick reads main again
        world.drive(d)

    if case == "someone else pushed first":
        push_by_someone_else(world, tmp_path)
    move_on_main(world, "a", "in-progress", "todo")
    drive_on()
    if case == "retaken twice":
        move_on_main(world, "a", "in-progress", "todo")
        drive_on()
    elif case == "taken on":
        d.store.update_control(lambda c: c.update(add=["a"]))
        drive_on()

    if case.startswith("someone else"):
        assert world.merged() == [] and world.final(d) == {"a": "user"} and "rereview" not in world.runner.roles()
        assert d.run["tasks"]["a"]["final"]["reason"].startswith("the branch moved past the approved commit ")
    else:
        assert world.merged() == [1] and world.final(d) == {"a": "merged"} and world.runner.roles()[-1] == "rereview"
    if case == "after a final fix":  # the fix that was to land unreviewed is in what the re-review reads
        reviewed = re.search(r"commit=(\w+)", world.comments(1)[0]["body"]).group(1)
        assert f"range: {reviewed}.." in world.runner.calls[-1].prompt


@pytest.mark.parametrize("pushed_since_by", ["nobody", "someone else"])
def test_a_run_taking_on_a_retake_whose_driver_died_reviews_what_it_pushed_unless_someone_else_pushed_since(world, tmp_path, pushed_since_by):
    world.plan(("a",))

    def retake(call):
        move_on_main(world, "a", "todo", "in-progress")
        commit_aside(call.cwd, "by the retake")
        push_head(call.cwd)
        return f"pr=https://github.com/o/r/pull/1\nchecks={sha(call.cwd)}"

    world.runner.behaviours.update(worker=[world.open_pr, retake], review=world.review(), rereview=world.review())
    d = world.driver(merge="none")
    world.drive(d)
    d.run["settings"]["merge"] = "all"
    move_on_main(world, "a", "in-progress", "todo")
    while world.runner.roles().count("worker") < 2:
        world.clock.t += so.REFRESH_SECONDS + 1
        d.tick()
    d.run["pid"] = d.run["tasks"]["a"]["agent"]["pid"] = None
    d.save()
    if pushed_since_by == "someone else":
        push_by_someone_else(world, tmp_path)

    taker = world.driver("two", slugs=["a"])
    world.drive(taker)
    if pushed_since_by == "someone else":
        assert world.merged() == [] and "rereview" not in world.runner.roles()
        assert taker.run["tasks"]["a"]["final"]["reason"].startswith("the branch moved past the approved commit ")
    else:
        assert world.merged() == [1] and world.runner.roles()[-1] == "rereview"


def test_a_retake_has_what_a_fix_pushed_before_giving_up_reviewed_too(world):
    world.plan(("a",))
    world.fail(1, "ci")

    def gives_up(call):
        world.passes(1)
        commit_aside(call.cwd, "by the fix")
        push_head(call.cwd)
        return "stopped=it gave up"

    def retake(call):
        move_on_main(world, "a", "todo", "in-progress")
        return f"pr=https://github.com/o/r/pull/1\nchecks={sha(call.cwd)}"

    world.runner.behaviours.update(worker=[world.open_pr, retake], review=world.review(), fix=gives_up, rereview=world.review())
    d = world.until_blocked(world.driver())
    assert world.final(d) == {"a": "dropped"}

    move_on_main(world, "a", "in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"a": "merged"} and world.runner.roles()[-2:] == ["worker", "rereview"]


def test_a_final_fix_that_left_a_low_unfixed_goes_to_a_re_review(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/0/2", risk="low"), **{"final-fix": world.fix(path="a.txt", unfixed=1)})
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "final-fix", "rereview"]
    assert world.final(d) == {"a": "merged"}
    assert not any(line.startswith("final_fix=") for line in d.run["tasks"]["a"]["report"])


def test_a_pr_rated_above_the_merge_policy_is_approved_and_left_to_the_user(world):
    world.plan(("a",))
    world.runner.behaviours["review"] = world.review(risk="high")
    d = world.driver(merge="medium")
    world.drive(d)
    assert world.host_calls("pr-merge") == []
    assert world.host_calls("pr-approve") == [["pr-approve", "1"]]
    assert d.run["tasks"]["a"]["final"]["reason"] == "approved; risk high is above merge=medium"


@pytest.mark.parametrize("task_areas, review_names, reason", [
    (["web/ui/forms"], "backend", "approved; touches web/ui/forms, which you review (web/ui)"),
    ([], "backend/api,ios", "approved; touches ios, which you review (ios)"),
    ([], None, "approved; the review named no areas, and you review web/ui ios"),
    (["web/uikit"], "web", None),  # a sibling sharing the prefix, and the parent
    ([], "", None),
])
def test_a_pr_in_an_area_the_user_reviews_or_whose_review_names_none_is_approved_and_left_to_them(world, task_areas, review_names, reason):
    world.plan(("a", *(["--areas", *task_areas] if task_areas else [])))
    world.runner.behaviours["review"] = world.review(areas=review_names)
    d = world.driver(review_areas=["web/ui", "ios"])
    world.drive(d)
    assert world.host_calls("pr-approve") == [["pr-approve", "1"]]
    assert world.merged() == ([] if reason else [1])
    assert d.run["tasks"]["a"]["final"]["reason"] == (reason or "PR #1 merged at risk low")


@pytest.mark.parametrize("areas, review_areas", [([], []), (["web/ui"], ["web/ui"])])
def test_a_marked_task_is_approved_and_left_to_the_user_under_merge_all_and_an_unmarked_one_merges(world, areas, review_areas):
    world.plan(("a", "--user-review", "check the layout", *(["--areas", *areas] if areas else [])), ("b",))
    world.runner.behaviours["review"] = world.review(areas="")
    d = world.driver(review_areas=review_areas)
    world.drive(d)
    assert world.host_calls("pr-approve") == [["pr-approve", "1"], ["pr-approve", "2"]]
    assert world.final(d) == {"a": "user", "b": "merged"} and world.merged() == [2]
    assert d.run["tasks"]["a"]["final"]["reason"] == "approved; you review this task: check the layout"


@pytest.mark.parametrize("merge, risk", [("medium", "high"), ("none", "low")])
def test_a_marked_pr_rated_above_the_merge_policy_is_left_to_the_user_with_both_reasons(world, merge, risk):
    world.plan(("a", "--user-review", "check the layout"))
    world.runner.behaviours["review"] = world.review(risk=risk)
    d = world.driver(merge=merge)
    world.drive(d)
    assert world.host_calls("pr-merge") == []
    assert d.run["tasks"]["a"]["final"]["reason"] == f"approved; risk {risk} is above merge={merge}; you review this task: check the layout"


def test_a_marked_task_shows_your_review_at_the_end_from_its_pick_pings_only_at_the_hand_over_and_is_in_the_report(world, capsys):
    world.plan(("a", "--user-review", "check the layout"), ("b", "--user-review", "try the deploy"), ("c",))
    world.runner.behaviours["worker"] = [world.runs_on, world.open_pr, world.open_pr]
    d = world.driver()
    d.tick()
    status = d.status()
    assert [(f["slug"], f["user_review"]) for f in status["in_flight"]] == [("a", "check the layout")]
    assert [q["slug"] for q in status["queue"]] == ["b", "c"] and not any("user_review" in q for q in status["queue"])
    d.write_status()
    cli.print_status(d.store, False)
    out = capsys.readouterr().out
    assert "  a\tworker · your review at the end\t" in out and "  next: b\tnext free slot\n" in out

    finish_running_worker(world, d, "a", world.runner.calls[0])
    world.drive_and_stop(d)
    assert world.pings.sent[0] == "a: left to you: approved; you review this task: check the layout"
    assert world.final(d) == {"a": "user", "b": "user", "c": "merged"}
    report = d.store.read_text("report.md")
    assert "## Left for your review\n- a: check the layout\n- b: try the deploy\n" in report


def test_a_held_marked_task_shows_your_review_at_the_end(world, capsys):
    world.plan(("a", "--user-review", "check the layout"))
    world.runner.behaviours["worker"] = [asks_and_holds(world)]
    d = world.driver()
    world.drive(d)
    assert d.run["tasks"]["a"]["held"] == "q"
    cli.print_status(d.store, False)
    assert "  a\theld on q · your review at the end\t#1\n" in capsys.readouterr().out


def test_a_run_reviews_the_areas_of_its_flag_in_place_of_the_repos_and_none_with_none(world, monkeypatch, capsys):
    world.plan(("a", "--areas", "web/ui"), ("b", "--areas", "web/ui"), ("c", "--areas", "web/ui"))
    sdd("init", "--review-area", "web/ui", cwd=world.repo)
    monkeypatch.setattr(cli, "detach", lambda cmd, cwd, log: 4242)
    world.runner.behaviours["review"] = world.review(areas="web/ui")

    def run(slug, *flags):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", slug, "--detach", "--run", slug, "--merge", "all", "--ui-port", "0", *flags])
        cli.main()
        d = world.make_driver(f"repo/.git/sdd-orchestrate/{slug}")
        d.resume()
        world.drive_and_stop(d)
        capsys.readouterr()
        cli.print_status(d.store, False)
        return d.settings["review_areas"], d.run["tasks"][slug]["final"]["state"], capsys.readouterr().out.splitlines()[0]

    assert run("a") == (["web/ui"], "user", "run a finished: stopped; merge=all, review=web/ui, concurrency 1")
    assert run("b", "--review-area", "backend", "ios") == (["backend", "ios"], "merged", "run b finished: done; merge=all, review=backend,ios, concurrency 1")
    assert run("c", "--review-area", "none") == ([], "merged", "run c finished: done; merge=all, review=none, concurrency 1")
    world.plan(("d", "--areas", "web/ui", "--user-review", "check the layout"))
    assert run("d", "--review-area", "none") == ([], "user", "run d finished: stopped; merge=all, review=none, concurrency 1")
    for bad in (["none", "ios"], ["web/ui/"], ["/web"], ["web//ui"], ["[x]"]):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--detach", "--review-area", *bad])
        with pytest.raises(SystemExit, match="invalid review area"):
            cli.main()


def start_detached(world, monkeypatch, *argv):
    """`sdd orchestrate start --detach` in the repo; the run's driver comes from `world.make_driver(RUN_R)`."""
    monkeypatch.setattr(cli, "detach", lambda cmd, cwd, log: 4242)
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--detach", "--ui-port", "0", *argv])
    cli.main()


RUN_R = "repo/.git/sdd-orchestrate/r"


def test_an_ended_run_started_again_by_its_name_keeps_its_settings_and_tasks_unless_flags_replace_them(world, monkeypatch, capsys):
    world.plan(("a",), ("b",), ("c",), ("d",))
    start_detached(world, monkeypatch, "a", "b", "--run", "r", "--merge", "all", "--approve", "no", "--concurrency", "4", "--review-area", "none",
                   "--budget", "9", "--replan-limit", "5", "--model-light", "haiku")
    first = world.make_driver(RUN_R)
    first.resume()
    add(first, "c")
    world.drive_and_stop(first)
    assert world.final(first) == {"a": "merged", "b": "merged", "c": "merged"}
    store = first.store
    report = store.read_text("report.md")
    sdd("init", "--review-area", "web/ui", "--model-light", "opus", "--model-default", "opus", cwd=world.repo)  # the run's choices win over these
    capsys.readouterr()

    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    assert again.settings == {**first.settings, "slugs": ["a", "b", "c"]}
    assert (again.run["allowed"], again.run["tasks"], again.run["picked"], again.run["finished"]) == (["a", "b", "c"], {}, 0, None)
    assert again.run["started"] != first.run["started"]
    assert capsys.readouterr().err.splitlines()[-1] == (
        "starting ended run r again with its earlier settings: merge=all, approve=no, concurrency 4, review=none, budget 9 tasks, replan limit 5, "
        f"models light=haiku, default=the agent tool's own, stronger={so.DEFAULT_MODELS['stronger']}, push-dropped=committed; over 3 tasks; "
        f"its report is now {os.path.join(store.dir, 'report-1.md')}")
    assert store.read_text("report-1.md") == report and store.read_text("report.md") is None
    again.resume()
    world.drive(again)
    second_report = store.read_text("report.md")

    start_detached(world, monkeypatch, "d", "--run", "r", "--merge", "low")
    third = world.make_driver(RUN_R)
    assert third.settings == {**first.settings, "slugs": ["d"], "merge": "low"}
    assert third.run["allowed"] == ["d"]
    assert capsys.readouterr().err.splitlines()[-1].startswith("starting ended run r again with its earlier settings, but for what --merge, "
                                                               "the tasks given replaced: merge=low, approve=no, concurrency 4, ")
    assert (store.read_text("report-1.md"), store.read_text("report-2.md")) == (report, second_report)


def test_an_ended_run_over_every_task_covers_every_task_again_and_those_added_to_it_but_not_one_gone_from_main(world, monkeypatch, capsys):
    world.plan(("a",))
    start_detached(world, monkeypatch, "--run", "r", "--merge", "all")
    first = world.make_driver(RUN_R)
    first.resume()
    world.plan(("x",), ("y", "--needs", "user"))
    add(first, "x", "y")
    world.drive_and_stop(first)
    assert world.final(first) == {"a": "merged", "x": "merged", "y": "merged"}
    world.plan(("z",))
    world.on_main(lambda p: (p / "docs/tasks/done/2026-01-01/x.md").unlink(), "drop x")
    capsys.readouterr()

    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    assert (again.settings["slugs"], again.run["allowed"], again.run["added"]) == ([], ["z", "y"], ["y"])
    err = capsys.readouterr().err
    assert "run r drops what is no longer a task on main: x\n" in err
    assert "; over 2 tasks: every startable task, and those added to it; its report is now " in err


def test_a_run_started_again_by_its_name_keeps_what_was_pending_on_a_pr_it_dropped(world, monkeypatch):
    world.plan(("a",))
    claim_on_main(world, "a")
    store = world.store(RUN_R)
    store.write("run.json", {"finished": 1, "settings": {"slugs": ["a"]}, "tasks": {"a": {"pr": 1, "holding": "q", "final": {"state": "dropped"}}}})
    for _ in range(2):  # started again without having taken the PR on, too
        start_detached(world, monkeypatch, "--run", "r")
        again = world.make_driver(RUN_R)
        assert again.run["let_go"]["a"]["holding"] == "q"
        store.write("run.json", {**again.run, "finished": 1})


@pytest.mark.parametrize("scope", [[], ["--target"]])
def test_an_ended_named_or_target_run_drops_its_tasks_gone_from_main_and_fails_to_start_once_none_is_left(world, monkeypatch, capsys, scope):
    world.plan(("a",), ("b",))
    start_detached(world, monkeypatch, *scope, "a", "b", "--run", "r", "--merge", "all")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    world.on_main(lambda p: (p / "docs/tasks/done/2026-01-01/a.md").unlink(), "drop a")
    capsys.readouterr()

    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    assert (again.settings["targets"], again.settings["slugs"]) == ((["b"], []) if scope else ([], ["b"]))
    assert (list(again.run["targets"]), again.run["allowed"]) == ((["b"], None) if scope else ([], ["b"]))
    assert "run r drops what is no longer a task on main: a\n" in capsys.readouterr().err
    again.resume()
    world.drive(again)
    world.on_main(lambda p: (p / "docs/tasks/done/2026-01-01/b.md").unlink(), "drop b")
    store = again.store
    store.write_text("control.json", '{"pause": ["b"]}')
    ended = {f: store.read_text(f) for f in ("run.json", "report.md", "control.json")}

    with pytest.raises(SystemExit, match="none of run r's tasks is on main any more"):
        start_detached(world, monkeypatch, "--run", "r")
    assert {f: store.read_text(f) for f in ("run.json", "report.md", "control.json")} == ended
    assert not world.at(again.orch).exists()


def test_an_ended_run_over_targets_isnt_started_again_over_the_slugs_it_was_also_given_once_its_targets_left_main(world, monkeypatch):
    world.plan(("a",), ("b",))
    start_detached(world, monkeypatch, "b", "--target", "a", "--run", "r", "--merge", "all")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    assert world.final(first) == {"a": "merged"}
    world.on_main(lambda p: (p / "docs/tasks/done/2026-01-01/a.md").unlink(), "drop a")

    with pytest.raises(SystemExit, match="none of run r's tasks is on main any more"):
        start_detached(world, monkeypatch, "--run", "r")


def test_a_named_task_an_ended_run_held_is_taken_on_by_the_run_started_again_once_its_question_is_answered(world, monkeypatch):
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=world.fix())
    start_detached(world, monkeypatch, "a", "--run", "r", "--merge", "all")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)  # ends with the PR held
    assert first.run["tasks"]["a"]["held"] == "q"
    world.on_main(answer_q, "answer q")

    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    again.resume()
    world.drive(again)
    assert world.final(again) == {"a": "merged"}


@pytest.mark.parametrize("answered", ["before the restart", "while the restarted run goes", "after the restarted run ended too"])
def test_an_ended_run_over_every_task_started_again_by_its_name_takes_on_the_pr_it_left_held(world, monkeypatch, answered):
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=world.fix())
    start_detached(world, monkeypatch, "--run", "r", "--merge", "all", "--concurrency", "2")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    assert first.run["tasks"]["a"]["held"] == "q" and first.run["finished"]
    if answered == "before the restart":
        world.on_main(answer_q, "answer q")
    if answered == "while the restarted run goes":
        world.plan(("c",))
        world.runner.behaviours["worker"] = lambda call: "RUNNING"  # c keeps the run going

    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    again.resume()
    if answered == "before the restart":
        assert again.run["tasks"]["a"]["pr"] == 1
        world.drive(again)
        assert world.final(again) == {"a": "merged"}
        return
    if answered == "after the restarted run ended too":
        world.drive(again)
        left = "a: it was left in progress by this run's earlier start (PR #1), which ended: "
        assert "a" not in again.run["tasks"] and blocked_alerts(again) == [BLOCKED + f"  {left}this run takes its PR on once question q is answered"]
        world.drive_and_stop(again)
        restart = "`sdd orchestrate start --detach --run r` takes its PR on"
        assert f"## Never started\n- {left}question q waits for your answer; once it's answered, {restart}\n" in report_of(again)
        world.on_main(answer_q, "answer q")
        start_detached(world, monkeypatch, "--run", "r")
        third = world.make_driver(RUN_R)
        third.resume()
        world.drive(third)
        assert world.final(third) == {"a": "merged"}
        return
    again.tick()
    assert "a" not in again.run["tasks"] and again.run["take_on"] == ["a"] and again.run["tasks"]["c"]["agent"]
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    again.tick()
    assert again.run["tasks"]["a"]["pr"] == 1 and "a" not in again.run["take_on"]
    assert "held question q is answered on main" in next(c for c in world.runner.calls if c.role == "fix").prompt


def test_a_run_over_every_task_started_again_takes_a_task_it_left_held_once_it_is_released(world, monkeypatch):
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world))
    start_detached(world, monkeypatch, "--run", "r")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    again.resume()
    world.until_blocked(again)
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    world.on_main(lambda p: (answer_q(p), (p / "docs/tasks/in-progress/a.md").rename(p / "docs/tasks/todo/a.md")), "release a")
    world.clock.t += so.REFRESH_SECONDS + 1
    assert not again.tick()
    assert again.run["tasks"]["a"]["agent"]["role"] == "worker"


def test_an_ended_run_started_again_by_its_name_over_other_tasks_still_takes_on_the_pr_it_left_held(world, monkeypatch):
    world.plan(("a",), ("b",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), world.open_pr], fix=world.fix())
    start_detached(world, monkeypatch, "a", "--run", "r", "--merge", "all")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    world.on_main(answer_q, "answer q")

    start_detached(world, monkeypatch, "b", "--run", "r")
    again = world.make_driver(RUN_R)
    assert again.run["allowed"] == ["b", "a"] and again.run["tasks"]["a"]["pr"] == 1
    assert cli.run_covers(str(world.repo), again.store.sibling_runs(), "r", again.run, "a")
    again.resume()
    world.drive(again)
    assert world.final(again) == {"a": "merged", "b": "merged"}


@pytest.mark.parametrize("restarted", ["r, which took the PR over", "first, while r is still going"])
@pytest.mark.parametrize("q2", ["answered", "open, blocking only another task"])
def test_a_run_started_again_goes_by_the_newer_hold_of_a_pr_taken_over_not_the_older_one(world, monkeypatch, q2, restarted):
    world.plan(("a",))

    def fix_holding(call):
        world.on_main(lambda p: ask_q(p, q="q2"), "ask q2")
        return world.fix(extra="\nheld=q2")(call)
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=[fix_holding, world.fix()])
    start_detached(world, monkeypatch, "a", "--run", "first")
    first = world.make_driver("repo/.git/sdd-orchestrate/first")
    first.resume()
    world.drive_and_stop(first)
    world.on_main(answer_q, "answer q")
    start_detached(world, monkeypatch, "--run", "r")  # over every task: takes a over from first, whose fix holds it on q2
    r = world.make_driver(RUN_R)
    r.resume()
    world.drive_and_stop(r)
    assert r.run["tasks"]["a"]["held"] == "q2" and first.store.read("run.json")["tasks"]["a"]["held"] == "q"

    if q2 == "answered":
        world.on_main(lambda p: answer_q(p, q="q2"), "answer q2")
    else:
        world.plan(("b", "--needs", "user"))  # skipped by r, so not a task it waits on
        path = "docs/questions/open/q2.md"
        world.on_main(lambda p: (p / path).write_text((p / path).read_text().replace("blocks: [a]", "blocks: [b]")), "q2 blocks b")
    if restarted.startswith("r"):
        start_detached(world, monkeypatch, "--run", "r")
        again = world.make_driver(RUN_R)
    else:
        r.store.write("run.json", {**r.run, "pid": os.getpid(), "finished": None})  # other work keeps r going
        start_detached(world, monkeypatch, "--run", "first")
        again = world.make_driver("repo/.git/sdd-orchestrate/first")
    again.resume()
    if q2 != "answered":
        assert "a" not in again.run["tasks"] and again.run["take_on"] == ["a"]
        if restarted.startswith("r"):
            world.drive(again)  # it waits on q2, not on first's answered q
            assert ("  a: it was left in progress by this run's earlier start (PR #1), which ended: this run takes its PR on once "
                    "question q2 is answered") in blocked_alerts(again)[0]
        return
    assert "a: PR #1 was held on q2, now answered: resuming it" in texts(again)
    again.tick()
    assert "held question q2 is answered on main" in [c for c in world.runner.calls if c.role == "fix"][-1].prompt


def held_by_run_r_started_again(world, monkeypatch, q_blocks="a"):
    """Task a's PR #1, held on question q (blocking `q_blocks`) by run r over a, which ended and was started again: the
    PR waits in its `take_on` for q's answer. The restarted driver, not yet ended."""
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=world.fix())
    start_detached(world, monkeypatch, "a", "--run", "r")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    if q_blocks != "a":
        world.plan((q_blocks,))
        path = "docs/questions/open/q.md"
        world.on_main(lambda p: (p / path).write_text((p / path).read_text().replace("blocks: [a]", f"blocks: [{q_blocks}]")), "q blocks another")
    start_detached(world, monkeypatch, "--run", "r")
    again = world.make_driver(RUN_R)
    again.resume()
    assert "a" not in again.run["tasks"] and again.run["take_on"] == ["a"]
    return again


def test_a_pr_a_run_started_again_left_waiting_is_taken_on_by_a_run_over_every_task_once_that_run_ended(world, monkeypatch):
    world.drive_and_stop(held_by_run_r_started_again(world, monkeypatch))
    world.on_main(answer_q, "answer q")
    start_detached(world, monkeypatch, "--run", "every", "--merge", "all")
    d = world.make_driver("repo/.git/sdd-orchestrate/every")
    d.resume()
    world.drive(d)
    assert world.final(d) == {"a": "merged"}


def test_a_pr_a_run_started_again_and_going_waits_to_take_on_is_that_runs_and_isnt_added_to_another(world, monkeypatch):
    held_by_run_r_started_again(world, monkeypatch, q_blocks="b")  # q no longer blocks a: only r's record says a waits on it
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    start_detached(world, monkeypatch, "c", "--run", "named", "--concurrency", "2")
    d = world.make_driver("repo/.git/sdd-orchestrate/named")
    d.resume()
    d.tick()
    add(d, "a")
    d.tick()
    assert "a" not in d.run["tasks"]
    assert any("a belongs to run r (PR #1), which is going" in t for t in added_notices(d))


def claims_for_r(world, call):
    """A worker's claim, which names run r as `sdd start` stamps it, and its branch. Returns its slug."""
    slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
    claim_on_main(world, slug, run=f"{so.socket.gethostname()}:r")
    branch_off_main(call.cwd, slug)
    return slug


def opens_pr_for_r(world):
    def worker(call):
        claims_for_r(world, call)
        return world.push_pr(call)
    return worker


def run_r(world, monkeypatch, *argv):
    start_detached(world, monkeypatch, *argv, "--run", "r")
    d = world.make_driver(RUN_R)
    d.resume()
    return d


def left_two_prs_to_the_user(world, monkeypatch, left="user"):
    """Run r over a and b, ended with both PRs (#1, #2) approved and left to the user, as its merge policy says. With
    `left="closed"`, its record says the user closed them, though the host has them open again."""
    world.plan(("a",), ("b",))
    world.runner.behaviours["worker"] = opens_pr_for_r(world)
    first = world.drive_and_stop(run_r(world, monkeypatch, "a", "b", "--merge", "none", "--concurrency", "2"))
    assert world.final(first) == {"a": "user", "b": "user"} and sorted(world.runner.roles()) == ["review", "review", "worker", "worker"]
    if left == "closed":
        state = first.store.read("run.json")
        for t in state["tasks"].values():
            t["final"].update(state="closed", reason=f"by you (PR #{t['pr']})", left=t["final"]["reason"])
        first.store.write("run.json", state)
    return first


@pytest.mark.parametrize("left", ["user", "closed"])
def test_an_ended_run_started_again_naming_the_prs_it_left_to_the_user_takes_them_on(world, monkeypatch, left):
    left_two_prs_to_the_user(world, monkeypatch, left)
    start_detached(world, monkeypatch, "a", "b", "--run", "r", "--merge", "all")
    again = world.make_driver(RUN_R)
    assert set(again.run["left"]) == {"a", "b"}
    again.resume()
    world.drive(again)
    assert {s: t["pr"] for s, t in again.run["tasks"].items()} == {"a": 1, "b": 2}
    assert world.runner.roles()[4:] == [] and world.final(again) == {"a": "merged", "b": "merged"}


@pytest.mark.parametrize("since", ["claimed anew by another run", "taken on by another run"])
def test_a_pr_left_to_the_user_that_another_run_has_since_isnt_taken_back_by_the_run_started_again(world, monkeypatch, since):
    left_two_prs_to_the_user(world, monkeypatch)
    other = f"{so.socket.gethostname()}:other"
    if since.startswith("claimed"):
        path = "docs/tasks/in-progress/a.md"
        world.on_main(lambda p: (p / path).write_text((p / path).read_text().replace(":r\n", ":other\n", 1)), "claim a anew")
    else:
        lock_from(world, "a", other)
    start_detached(world, monkeypatch, "a", "b", "--run", "r")
    again = world.make_driver(RUN_R)
    assert set(again.run["left"]) == {"b"} and again.run["earlier"]["a"]["final"]["state"] == "user"


@pytest.mark.parametrize("left, did", [("user", "left it to you"), ("closed", "left it to you, who closed its PR")])
def test_an_ended_run_started_again_naming_neither_pr_it_left_to_the_user_leaves_both_and_says_what_its_earlier_start_did(world, monkeypatch, left, did):
    left_two_prs_to_the_user(world, monkeypatch, left)
    world.plan(("c", "--after", "a"))
    start_detached(world, monkeypatch, "c", "--run", "r", "--allow-outside-prereqs")
    again = world.make_driver(RUN_R)
    again.resume()
    world.drive_and_stop(again)
    assert world.runner.roles()[4:] == [] and again.run["tasks"] == {}
    assert blocked_alerts(again) == [BLOCKED + f"  c: prerequisite a is in-progress, claimed by run r (going, but its earlier start {did}): "
                                     "this run leaves it to whoever has it"]
    assert so.claim_verdict(again.store.sibling_runs(), "b", f"{so.socket.gethostname()}:r") == ("orphaned", f"ended, after its earlier start {did}", None)


def test_a_pr_left_to_the_user_is_taken_back_by_a_later_start_naming_it_after_one_that_didnt(world, monkeypatch):
    left_two_prs_to_the_user(world, monkeypatch)
    world.plan(("c", "--after", "a"))
    start_detached(world, monkeypatch, "c", "--run", "r", "--allow-outside-prereqs")
    between = world.make_driver(RUN_R)
    between.resume()
    assert world.drive_and_stop(between).run["tasks"] == {}
    start_detached(world, monkeypatch, "a", "--run", "r", "--merge", "all")
    again = world.make_driver(RUN_R)
    assert set(again.run["left"]) == {"a"} and set(again.run["earlier"]) == {"b"}
    again.resume()
    world.drive(again)
    assert world.runner.roles()[4:] == [] and world.final(again) == {"a": "merged"}


def commits_then_works_on(world, slug="b"):
    """A worker of run r that claims, branches, commits `part one`, leaves `draft.txt` uncommitted and goes on."""
    def worker(call):
        assert claims_for_r(world, call) == slug
        (world.at(call.cwd) / "done.txt").write_text("done\n")
        commit(call.cwd, "part one")
        (world.at(call.cwd) / "draft.txt").write_text("half done\n")
        return "RUNNING"
    return worker


def stop(world, d, now=False):
    d.store.update_control(lambda c: c.update(stop=True, stop_now=now))
    world.drive(d)
    assert d.run["finished"]["how"] == "stopped"
    return d


def stopped_in_flight(world, monkeypatch):
    """Run r stopped at once with a's PR #1 not reviewed yet, its reviewer at work, b's worker at work, with a commit and a
    draft, and u's PR #2 left to the user, who reviews it."""
    world.plan(("u", "--user-review", "check the layout"), ("a",), ("b",))
    opens = opens_pr_for_r(world)
    world.runner.behaviours["worker"] = [opens, commits_then_works_on(world), opens]
    reviewer = world.review()
    world.runner.behaviours["review"] = lambda call: "RUNNING" if "Task a," in call.prompt else reviewer(call)
    d = run_r(world, monkeypatch, "u", "a", "b", "--merge", "all", "--concurrency", "3")
    for _ in range(3):
        d.tick()
    assert world.final(d) == {"u": "user", "a": None, "b": None}
    world.runner.behaviours["review"] = reviewer
    return stop(world, d, now=True)


def test_a_stop_leaves_its_tasks_in_flight_for_the_next_run_with_their_work_pushed_and_doesnt_ping_for_them(world, monkeypatch, capsys):
    d = stopped_in_flight(world, monkeypatch)
    assert world.final(d) == {"u": "user", "a": "stopped", "b": "stopped"}
    assert remote_ref(world, "refs/heads/b") == sha(world.repo, "refs/heads/b~1")
    assert subject(world.repo, "refs/heads/b~1") == "part one" and shown(world.repo, "refs/heads/b", "draft.txt") == "half done"
    assert not remote_ref(world, "refs/sdd/owner/a")
    assert "| a | #1 |  | stopped: left for the next run, at its review step |" in report_of(d)
    assert "| b |  |  | stopped: left for the next run, at its worker step |" in report_of(d)
    capsys.readouterr()
    cli.print_status(d.store, False)
    assert "  b\tstopped: left for the next run, at its worker step\n" in capsys.readouterr().out
    assert not [p for p in world.pings.sent if p.startswith(("a:", "b:"))]


@pytest.mark.parametrize("by", ["a fresh start naming them", "the run started again by name", "a run over every task", "an add to a run going"])
def test_any_run_over_the_tasks_a_stop_left_takes_each_on_from_its_step_but_not_the_pr_left_to_the_user(world, monkeypatch, capsys, by):
    stopped_in_flight(world, monkeypatch)
    hints = claims_next(world, monkeypatch, capsys)
    assert hints["a"].startswith("`sdd orchestrate start --detach a` takes PR #1 on, and so does `sdd orchestrate add a`")
    assert hints["b"].startswith("`sdd orchestrate start --detach b` takes it on, and so does `sdd orchestrate add b`")
    part_one, wip = sha(world.repo, "refs/heads/b~1"), sha(world.repo, "refs/heads/b")
    before = len(world.runner.calls)
    world.runner.behaviours["worker"] = world.push_pr
    if by.startswith("the run"):
        d = run_r(world, monkeypatch)
    else:
        if by.startswith("an add"):
            world.plan(("c",))
            world.runner.behaviours["worker"] = [world.runs_on, world.push_pr]
        named = {"a fresh": ["u", "a", "b"], "an add ": ["c"]}.get(by[:7], [])
        start_detached(world, monkeypatch, *named, "--run", "next", "--merge", "all", "--concurrency", "3")
        d = world.make_driver("repo/.git/sdd-orchestrate/next")
        d.resume()
    if by.startswith("an add"):
        d.tick()
        before += 1
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "add", "a", "b", "--run", "next"])
        cli.main()
        for _ in range(6):
            world.clock.t += so.REFRESH_SECONDS + 1
            d.tick()
        assert world.final(d) == {"c": None, "a": "merged", "b": "merged"}
    else:
        world.drive(d)
        assert world.final(d) == {"a": "merged", "b": "merged"}
    calls = world.runner.calls[before:]
    assert [c.role for c in calls if "Task a," in c.prompt] == ["review"]
    worker, review = [c for c in calls if "Task b," in c.prompt]
    assert (worker.role, review.role) == ("worker", "review") and len(calls) == 3
    assert "The task is already claimed by this run: don't claim it again." in worker.prompt
    assert f"the worktree is on branch b at {wip[:12]}" in worker.prompt and f"  {part_one[:12]} part one\n" in worker.prompt
    assert "That attempt ended (stopped): left for the next run, at its worker step" in worker.prompt


def test_a_start_whose_task_waits_on_one_a_stop_left_takes_that_one_on_through_its_target(world, monkeypatch):
    stopped_in_flight(world, monkeypatch)
    world.plan(("t", "--after", "b"))
    world.runner.behaviours["worker"] = [world.push_pr, world.open_pr]
    d = world.drive(world.driver("repo/.git/sdd-orchestrate/next", targets=["t"]))
    assert world.final(d) == {"b": "merged", "t": "merged"}


@pytest.mark.parametrize("policy", ["committed", "all", "none"])
def test_a_fix_round_cut_off_by_a_stop_goes_on_with_its_commits_pushed_and_its_uncommitted_work_named(world, policy):
    world.plan(("a",))
    seen = {}

    def cut_off(call):
        seen["reviewed"] = sha(call.cwd)
        (world.at(call.cwd) / "fix.txt").write_text("half\n")
        seen["fix"] = commit(call.cwd, "half a fix") or sha(call.cwd)
        (world.at(call.cwd) / "draft.txt").write_text("draft\n")
        return "RUNNING"

    def goes_on(call):
        seen.update(head=sha(call.cwd), prompt=call.prompt)
        return world.fix()(call)

    world.runner.behaviours.update(review=world.review("0/0/1/0"), fix=[cut_off, goes_on])
    base = "repo/.git/sdd-orchestrate"
    first = world.driver(f"{base}/first", slugs=["a"], push_dropped=policy)
    for _ in range(3):
        first.tick()
    stop(world, first, now=True)
    assert first.run["tasks"]["a"]["final"]["reason"] == "left for the next run, at its fix step"
    on_pr = seen["reviewed"] if policy == "none" else seen["fix"]  # never the WIP commit: a review would take it for finished
    assert remote_ref(world, "refs/heads/a") == on_pr
    assert (seen["fix"] in first.run["tasks"]["a"]["pushes"]) == (policy != "none")  # so it gets a review even if no fix answers it
    wip =sha(world.repo, "refs/heads/a")
    assert subject(world.repo, wip).startswith("WIP: ")
    d = world.drive(world.driver(f"{base}/next", slugs=["a"]))
    assert world.runner.roles() == ["worker", "review", "fix", "fix", "rereview"] and world.final(d) == {"a": "merged"}
    assert seen["head"] == on_pr and sha(world.repo, "refs/sdd/attempts/a/1") == wip
    assert f"kept as refs/sdd/attempts/a/1 (`git log -p {on_pr[:12]}..refs/sdd/attempts/a/1`)" in seen["prompt"]


def test_a_pr_stopped_while_the_host_merges_it_goes_to_the_next_runs_merge_policy(world):
    world.plan(("a",))
    world.host.wait = True
    base = "repo/.git/sdd-orchestrate"
    first = world.driver(f"{base}/first", slugs=["a"])
    for _ in range(3):
        first.tick()
    stop(world, first)
    assert first.run["tasks"]["a"]["final"]["reason"] == "left for the next run, at its merge step" and world.requested() == [1]
    d = world.drive(world.driver(f"{base}/next", slugs=["a"], merge="none"))
    assert world.runner.roles() == ["worker", "review"]
    assert d.run["tasks"]["a"]["final"]["reason"] == "approved; risk low is above merge=none"
    assert world.requested() == []  # the merge the first run asked for would land it against this run's policy


def test_a_merge_a_stopped_run_asked_for_stands_while_the_next_run_cant_take_its_pr_on(world):
    world.plan(("a",))
    world.host.wait = True
    base = "repo/.git/sdd-orchestrate"
    first = world.driver(f"{base}/first", slugs=["a"])
    for _ in range(3):
        first.tick()
    stop(world, first)
    mine = world.tmp / "mine"
    vcs(world.repo).worktree_add(mine.path, "origin/a")
    vcs(mine).switch_create("a", "HEAD", force=True)
    d = world.driver(f"{base}/next", slugs=["a"])
    d.tick()
    assert "its branch is checked out in" in d.run["cant_take"]["a"] and world.requested() == [1]
    vcs(world.repo).worktree_remove(mine.path)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert world.host_calls("pr-cancel-merge") == [["pr-cancel-merge", "1"]] and "a" in d.run["tasks"]


def test_a_question_answered_before_the_stop_doesnt_start_a_fix_ahead_of_the_review_still_to_come(world):
    world.plan(("a",))
    world.on_main(ask_q, "ask q")
    world.on_main(answer_q, "answer q")
    base = "repo/.git/sdd-orchestrate"
    first = world.driver(f"{base}/first", slugs=["a"])
    first.tick()
    stop(world, first)
    world.drive(world.driver(f"{base}/next", slugs=["a"]))
    assert world.runner.roles() == ["worker", "review"] and world.merged() == [1]


def session_claims_b_anew(world):
    """b, claimed for run r, released and claimed by a session, as main has it."""
    path, stamp = "docs/tasks/in-progress/b.md", f" a1b2c3 run={so.socket.gethostname()}:r\n"
    world.on_main(lambda p: (p / path).write_text((p / path).read_text().replace(stamp, " d4e5f6\n")), "claim b anew")


@pytest.mark.parametrize("since", ["released and claimed by a session", "left to the user by the run that took it on"])
def test_a_task_a_stop_left_that_someone_had_since_is_taken_on_by_no_run(world, monkeypatch, since):
    world.plan(("b",))
    world.runner.behaviours["worker"] = [commits_then_works_on(world)]
    first = run_r(world, monkeypatch, "b", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    world.clock.t += 1
    if since.startswith("released"):
        session_claims_b_anew(world)
    else:
        world.runner.behaviours["worker"] = [world.push_pr]
        taker = world.drive_and_stop(world.driver("repo/.git/sdd-orchestrate/taker", slugs=["b"], merge="none"))
        assert world.final(taker) == {"b": "user"}
        start_detached(world, monkeypatch, "--run", "taker", "--merge", "all")
        taker = world.make_driver("repo/.git/sdd-orchestrate/taker")
        taker.resume()
        assert world.drive_and_stop(taker).run["tasks"] == {}
    ran = len(world.runner.calls)
    fresh = world.drive_and_stop(world.driver("repo/.git/sdd-orchestrate/next", slugs=["b"]))
    again = world.drive_and_stop(run_r(world, monkeypatch))
    assert len(world.runner.calls) == ran and fresh.run["tasks"] == again.run["tasks"] == {}
    assert "left" not in again.run  # or it would take on a PR the session opened


def started_again_waiting_for_bs_branch(world, monkeypatch, *argv):
    """Run r stopped with b in flight before its PR, then started again by name with b's branch checked out in a session's
    worktree. Returns the run's driver and that worktree."""
    world.plan(("b",))
    world.runner.behaviours["worker"] = [commits_then_works_on(world)]
    first = run_r(world, monkeypatch, "b", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    world.clock.t += 1
    mine = os.path.join(world.backend.root, "mine")
    vcs(world.repo).worktree_add(mine, branch="b")
    again = run_r(world, monkeypatch, *argv)
    assert again.run["take_on"] == ["b"] and again.run["tasks"] == {}
    return again, mine


def session_opens_bs_pr(world, mine):
    """A session claims b anew, opens its PR #1 from the worktree it has the branch in, and frees the branch."""
    session_claims_b_anew(world)
    world.push_pr(Call("worker", "Task b,", mine, None, None, None))
    vcs(world.repo).worktree_remove(mine)


@pytest.mark.parametrize("added", ["after a refresh saw the claim", "before one did"])
def test_a_stopped_task_a_session_claims_while_the_run_started_again_waits_for_it_is_taken_on_only_by_an_add(world, monkeypatch, added):
    again, mine = started_again_waiting_for_bs_branch(world, monkeypatch)
    session_opens_bs_pr(world, mine)
    if added.startswith("after"):
        world.clock.t += so.REFRESH_SECONDS + 1
        world.until_blocked(again)
        assert world.runner.roles() == ["worker"] and again.run["tasks"] == {} and world.merged() == []
    world.runner.behaviours["fix"] = world.fix()  # for the changed claim, when one refresh brings it with the add
    add(again, "b")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(again)
    assert world.final(again) == {"b": "merged"}


def test_a_stopped_task_given_up_while_it_waits_leaves_the_scope_of_a_run_started_again_over_another_task(world, monkeypatch):
    world.plan(("c",))
    again, _ = started_again_waiting_for_bs_branch(world, monkeypatch, "c")
    session_claims_b_anew(world)
    world.runner.behaviours["worker"] = world.open_pr
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(again)
    assert world.final(again) == {"c": "merged"} and again.run["finished"] and again.run["allowed"] == ["c"]


def test_a_stopped_task_another_run_took_and_left_to_the_user_isnt_taken_back_by_a_run_resumed_waiting_for_it(world, monkeypatch):
    again, mine = started_again_waiting_for_bs_branch(world, monkeypatch)
    again.run["pid"] = None  # its driver died
    again.save()
    vcs(world.repo).worktree_remove(mine)
    world.runner.behaviours["worker"] = world.push_pr
    taker = world.drive_and_stop(world.driver("repo/.git/sdd-orchestrate/taker", slugs=["b"], merge="none"))
    assert world.final(taker) == {"b": "user"}
    resumed = world.make_driver(RUN_R)
    resumed.resume()
    world.clock.t += so.REFRESH_SECONDS + 1
    world.until_blocked(resumed)
    assert world.runner.roles() == ["worker", "worker", "review"] and resumed.run["tasks"] == {} and world.merged() == []


def test_a_task_the_user_adds_back_to_the_run_that_dropped_it_stays_waiting_whoever_claimed_it_since_the_earlier_stop(world, monkeypatch):
    again, mine = started_again_waiting_for_bs_branch(world, monkeypatch)
    vcs(world.repo).worktree_remove(mine)
    world.runner.behaviours["worker"] = lambda call: "stopped=needs re-planning: it overlaps a"
    world.clock.t += so.REFRESH_SECONDS + 1
    world.until_blocked(again)
    assert world.final(again) == {"b": "dropped"}
    vcs(world.repo).worktree_add(mine, branch="b")
    session_claims_b_anew(world)
    world.push_pr(Call("worker", "Task b,", mine, None, None, None))
    add(again, "b")
    for _ in range(2):
        world.clock.t += so.REFRESH_SECONDS + 1
        again.tick()
    assert again.run["take_on"] == ["b"]
    vcs(world.repo).worktree_remove(mine)
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(again)
    assert world.final(again) == {"b": "merged"}


def test_a_task_the_run_let_go_before_another_run_took_it_on_and_was_stopped_is_taken_on_by_the_run_started_again(world, monkeypatch):
    world.plan(("b",))
    world.runner.behaviours["worker"] = opens_pr_for_r(world)
    first = world.drive_and_stop(run_r(world, monkeypatch, "b", "--merge", "none"))
    assert world.final(first) == {"b": "user"}
    world.clock.t += 1
    world.host.wait = True
    taker = world.driver("repo/.git/sdd-orchestrate/taker", slugs=["b"])
    add(taker, "b")
    world.clock.t += so.REFRESH_SECONDS + 1
    taker.tick()
    stop(world, taker)
    assert world.final(taker) == {"b": "stopped"}
    world.host.wait = False
    world.clock.t += 1
    again = world.drive(run_r(world, monkeypatch, "--merge", "all"))
    assert world.runner.roles() == ["worker", "review"] and world.final(again) == {"b": "merged"}


def test_a_stopped_task_claimed_by_a_session_since_isnt_the_stopped_runs_once_that_one_is_started_again_and_going(world, monkeypatch):
    world.plan(("b",), ("c",))
    world.runner.behaviours["worker"] = [commits_then_works_on(world), world.runs_on, world.push_pr]
    first = run_r(world, monkeypatch, "b", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    session_claims_b_anew(world)
    again = run_r(world, monkeypatch, "c")
    again.tick()
    assert again.run["tasks"]["c"]["agent"] and again.run["earlier"]["b"]["final"]["state"] == "stopped"
    d = world.driver("repo/.git/sdd-orchestrate/next", slugs=["b"])
    assert "is in-progress outside any run on this machine" in d.held_outside("b", d.list["b"])["text"] and d.not_addable("b") is None

    def release(p):
        text = (p / "docs/tasks/in-progress/b.md").read_text()
        (p / "docs/tasks/todo/b.md").write_text("".join(line for line in text.splitlines(True) if not line.startswith("claimed:")))
        (p / "docs/tasks/in-progress/b.md").unlink()

    world.on_main(release, "release b")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["tasks"]["b"]["agent"]


def stopped_with_a_draft_off_its_pr(world):
    """A run stopped once its worker opened a's PR #1, with `draft.txt` left uncommitted: a WIP commit on the local branch."""
    world.plan(("a",))

    def opens_and_goes_on(call):
        world.open_pr(call)
        (world.at(call.cwd) / "draft.txt").write_text("draft\n")
        return "RUNNING"

    world.runner.behaviours["worker"] = opens_and_goes_on
    first = world.driver("repo/.git/sdd-orchestrate/first", slugs=["a"])
    first.tick()
    stop(world, first, now=True)
    assert subject(world.repo, "refs/heads/a").startswith("WIP: ")


def test_work_a_stop_kept_off_a_pr_that_merges_with_no_fix_is_named_in_the_report_of_the_run_that_took_it_on(world):
    stopped_with_a_draft_off_its_pr(world)
    wip = sha(world.repo, "refs/heads/a")
    d = world.drive(world.driver("repo/.git/sdd-orchestrate/next", slugs=["a"]))
    assert world.runner.roles() == ["worker", "review"] and world.final(d) == {"a": "merged"}
    assert "isn't on the PR is kept as refs/sdd/attempts/a/1" in report_of(d) and sha(world.repo, "refs/sdd/attempts/a/1") == wip


def test_commits_added_to_a_stopped_tasks_branch_since_the_stop_are_kept_and_wait_for_the_user(world):
    stopped_with_a_draft_off_its_pr(world)
    mine = os.path.join(world.backend.root, "mine")
    vcs(world.repo).worktree_add(mine, branch="a")
    commit_aside(mine, "added since")
    vcs(world.repo).worktree_remove(mine)
    d = world.until_blocked(world.driver("repo/.git/sdd-orchestrate/next", slugs=["a"]))
    assert subject(world.repo, "refs/heads/a") == "added since"
    assert [p for p in world.pings.sent if p.startswith("a: this run can't take its PR on: the local branch a has commits that aren't pushed")]


def test_a_stopped_task_whose_branch_is_checked_out_elsewhere_waits_for_the_user_and_frees_its_lock(world, monkeypatch):
    world.plan(("b",))
    world.runner.behaviours["worker"] = [commits_then_works_on(world), world.push_pr]
    first = run_r(world, monkeypatch, "b", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    mine = os.path.join(world.backend.root, "mine")
    vcs(world.repo).worktree_add(mine, branch="b")
    d = world.driver("repo/.git/sdd-orchestrate/next", slugs=["b"])
    world.until_blocked(d)
    assert len([p for p in world.pings.sent if p.startswith(f"b: this run can't take it on: its branch b is checked out in {mine}")]) == 1
    assert not remote_ref(world, "refs/sdd/owner/b")
    vcs(world.repo).worktree_remove(mine)
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"b": "merged"}


def test_a_stopped_task_is_taken_on_at_a_later_refresh_when_the_remote_goes_away_while_the_run_takes_it(world, monkeypatch):
    world.plan(("b",))
    world.runner.behaviours["worker"] = [commits_then_works_on(world), world.push_pr]
    first = run_r(world, monkeypatch, "b", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    head, outages = so.Driver.remote_head, [so.Unreachable(["git", "ls-remote"], "Could not resolve host: example.com")]

    def remote_head(self, slug):
        if outages:
            raise outages.pop()
        return head(self, slug)

    monkeypatch.setattr(so.Driver, "remote_head", remote_head)
    d = world.driver("repo/.git/sdd-orchestrate/next", slugs=["b"])
    assert not outages and d.run["tasks"] == {}
    world.drive(d)
    assert world.final(d) == {"b": "merged"}


def test_a_run_still_stopping_has_its_tasks_until_it_ended():
    state = {"pid": os.getpid(), "finished": None, "tasks": {"a": {"started": 1, "final": {"state": "stopped"}}}}
    assert so.run_having([("r", state)], "a")[3] and so.left_by_ended_run([("r", state)], "a") is None
    state["finished"] = {"how": "stopped"}
    assert so.left_by_ended_run([("r", state)], "a")[0] == "r"


def test_a_worker_stopped_before_its_first_commit_is_followed_by_one_on_the_claimed_tasks_branch_at_main(world, monkeypatch):
    world.plan(("b",))

    def claims_only(call):
        claims_for_r(world, call)
        return "RUNNING"

    world.runner.behaviours["worker"] = [claims_only, world.push_pr]
    first = run_r(world, monkeypatch, "b", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    d = world.drive(run_r(world, monkeypatch))
    assert world.final(d) == {"b": "merged"}
    assert "An earlier attempt left nothing on its branch: the worktree is on branch b at origin/main." in world.runner.calls[1].prompt


def claim_pr_open(world, slug, run=None):
    """The task's claim pushed to its claim branch with its PR open, not merged, as `sdd start` leaves it before the
    merge, by the run `run` (`<host>:<run>`) if given. Returns the PR's number."""
    pull(world.planner)
    world.planner.vcs.switch_create(f"claim/{slug}")
    path = (world.planner / f"{world.data}/tasks/todo/{slug}.md").rename(world.planner / f"{world.data}/tasks/in-progress/{slug}.md")
    stamp = "2026-12-21T10:00:00+01:00 dev@example.com d4e5f6" + (f" run={run}" if run else "")
    path.write_text(path.read_text().replace("---\n", f"---\nclaimed: {stamp}\n", 1))
    commit(world.planner, f"claim {slug}")
    world.planner.vcs.push("origin", f"HEAD:refs/heads/claim/{slug}")
    world.planner.vcs.switch_create("main", "refs/remotes/origin/main", force=True)
    return int(number(world.fake.pr_create("main", f"claim/{slug}", f"Claim task {slug}", "")))


@pytest.mark.parametrize("by", ["a fresh start naming it", "the run started again by name"])
def test_a_worker_stopped_with_its_claim_pr_open_leaves_the_task_to_the_next_run_which_closes_that_pr_and_claims_it(world, monkeypatch, by):
    world.plan(("c",))
    prs = []

    def claims_unmerged(call):
        prs.append(claim_pr_open(world, "c", run=f"{so.socket.gethostname()}:r"))
        return "RUNNING"

    world.runner.behaviours["worker"] = [claims_unmerged, world.open_pr]
    first = run_r(world, monkeypatch, "c", "--merge", "all")
    first.tick()
    stop(world, first, now=True)
    if by.startswith("the run"):
        d = run_r(world, monkeypatch)
    else:
        start_detached(world, monkeypatch, "c", "--run", "next", "--merge", "all")
        d = world.make_driver("repo/.git/sdd-orchestrate/next")
        d.resume()
    world.drive(d)
    assert world.final(d) == {"c": "merged"} and world.runner.roles().count("worker") == 2
    assert not remote_ref(world, "refs/heads/claim/c") and world.fake.pr_find_quietly("claim/c") == [] and prs == [1]
    assert f"c: the claim PR run r on {so.socket.gethostname()} left unmerged is closed: the run claims the task anew" in texts(d)


@pytest.mark.parametrize("two_merged, dropped_it_before", [(False, ()), (True, ()), (False, ("two",)), (False, ("two", "three"))])
def test_a_claim_pr_whose_runs_driver_died_is_taken_by_another_run_and_the_dead_run_resumed_gives_the_task_up(world, two_merged, dropped_it_before):
    world.plan(("c",))
    host = so.socket.gethostname()

    def claims_unmerged(call):
        claim_pr_open(world, "c", run=f"{host}:one")
        branch_off_main(call.cwd, "c")
        return "RUNNING"

    world.runner.behaviours["worker"] = [claims_unmerged, world.open_pr if two_merged else lambda call: "RUNNING"]
    dropped = {}
    for name in dropped_it_before:
        world.runner.behaviours["worker"][:0] = [lambda call: "Done!", lambda call: "Done!"]
        dropped[name] = world.until_blocked(world.driver(name, budget={"tasks": 1}))
        assert dropped[name].run["tasks"]["c"]["final"]["state"] == "dropped"
    one = world.driver("one", slugs=["c"])
    one.tick()
    world.runner.running.discard(one.run["tasks"]["c"]["agent"]["pid"])
    one.run["pid"] = one.run["tasks"]["c"]["agent"]["pid"] = None  # its driver and its agent died
    one.save()
    world.clock.t += 1
    two = dropped.get("two") or world.driver("two", slugs=["c"])
    if dropped:
        add(two, "c")
    two.tick()
    workers = 2 + 2 * len(dropped)
    assert world.runner.roles() == ["worker"] * workers and not remote_ref(world, "refs/heads/claim/c")
    if two_merged:
        world.drive(two)
        assert world.final(two) == {"c": "merged"}
    again = world.make_driver("one")
    again.resume()
    again.tick()
    assert again.run["tasks"]["c"]["final"]["state"] == "taken" and world.runner.roles().count("worker") == workers
    assert "c: run two took it on while this run's driver wasn't running" in texts(again)
    assert two_merged or world.at(two.run["tasks"]["c"]["worktree"]).is_dir() and two.run["tasks"]["c"]["agent"]["pid"] in world.runner.running


def test_a_run_that_takes_again_a_task_whose_claim_pr_a_stopped_run_left_keeps_it(world):
    world.plan(("c",))

    def claims_unmerged(call):
        claim_pr_open(world, "c", run=f"{so.socket.gethostname()}:two")
        branch_off_main(call.cwd, "c")
        return "RUNNING"

    world.runner.behaviours["worker"] = [lambda call: "Done!", lambda call: "Done!", claims_unmerged, lambda call: "RUNNING"]
    one = world.until_blocked(world.driver("one", budget={"tasks": 1}))
    assert one.run["tasks"]["c"]["final"]["state"] == "dropped"
    two = world.driver("two", slugs=["c"])
    two.tick()
    stop(world, two, now=True)
    add(one, "c")
    one.tick()
    assert world.runner.roles() == ["worker"] * 4 and not remote_ref(world, "refs/heads/claim/c")
    world.clock.t += so.REFRESH_SECONDS + 1
    one.tick()
    assert one.run["tasks"]["c"]["final"] is None and one.run["tasks"]["c"]["agent"]["pid"] in world.runner.running


@pytest.mark.parametrize("holder", ["a run going here", "a run on another machine", "a run with no state here", "a session"])
def test_a_claim_pr_of_a_run_that_may_still_have_the_task_or_of_a_session_is_left_alone(world, holder):
    world.plan(("c",), ("x",))
    here = so.socket.gethostname()
    if holder == "a run going here":
        world.driver("other", slugs=["x"])
    run = {"a run going here": f"{here}:other", "a run on another machine": "elsewhere:r", "a run with no state here": f"{here}:ghost"}.get(holder)
    pr = claim_pr_open(world, "c", run=run)
    d = world.driver("next", slugs=["c"])
    d.tick()
    assert "c" not in d.run["tasks"] and d.run["skipped"]["c"] == "claimed by another run or session"
    assert remote_ref(world, "refs/heads/claim/c") and world.fake.pr_find_quietly("claim/c") == [pr]
    assert world.runner.roles() == []


def test_a_run_started_again_takes_on_a_pr_it_left_that_waited_only_for_a_slot_freed_without_a_merge(world, monkeypatch):
    world.plan(("a",))

    def holds(call):
        world.on_main(ask_q, "ask q")
        claim_on_main(world, "a", run=f"{so.socket.gethostname()}:other")  # as a PR the run took over from another one has it
        branch_off_main(call.cwd, "a")
        return world.push_pr(call, held="q")

    world.runner.behaviours.update(worker=holds, fix=world.fix())
    start_detached(world, monkeypatch, "a", "--run", "r", "--merge", "all")
    first = world.make_driver(RUN_R)
    first.resume()
    world.drive_and_stop(first)
    world.plan(("c",))
    world.runner.behaviours["worker"] = world.runs_on
    start_detached(world, monkeypatch, "c", "--run", "r")  # at concurrency 1
    again = world.make_driver(RUN_R)
    again.resume()
    again.tick()
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    again.tick()
    assert "a" not in again.run["tasks"] and again.run["take_on"] == ["a"] and again.run["tasks"]["c"]["agent"]

    agent = again.run["tasks"]["c"]["agent"]  # c's worker stops for re-planning: its slot frees, and nothing merged
    world.ends(agent, "stopped=needs re-planning: it overlaps a")
    world.drive(again)
    assert world.final(again) == {"a": "merged", "c": "dropped"}


def test_a_run_started_before_runs_recorded_review_areas_resumes_with_none_and_merges_by_risk(world):
    world.plan(("a", "--areas", "web/ui"))
    d = world.driver()
    del d.run["settings"]["review_areas"]
    d.save()
    again = world.make_driver()
    again.resume()
    world.drive(again)
    assert world.final(again) == {"a": "merged"}


def review_after_main_moved(world, path, text):
    def reviewer(call):
        world.on_main(lambda p: (p / path).write_text(text), "someone else's change")
        return world.review()(call)
    return reviewer


def test_a_merge_the_host_holds_lands_when_it_does_and_one_a_required_check_fails_is_withdrawn_for_a_fix(world):
    world.plan(("a",))
    world.host.wait = True
    world.runner.behaviours.update(fix=world.fix())
    d = world.driver()
    for _ in range(3):
        d.tick()
    assert world.requested() == [1]
    assert d.status()["in_flight"][0]["step"] == "merging"

    world.fail(1, "unit-tests")
    d.tick()
    assert world.host_calls("pr-cancel-merge") == [["pr-cancel-merge", "1"]] and world.requested() == []
    fix = world.runner.calls[2]
    assert fix.role == "fix" and "a check the repo requires failed (unit-tests): read its output on the PR" in fix.prompt

    world.passes(1)
    for _ in range(3):
        d.tick()
    assert world.runner.roles() == ["worker", "review", "fix", "rereview"] and world.requested() == [1]
    world.land(1)
    world.drive(d)
    assert world.final(d) == {"a": "merged"}


def test_an_agent_that_ends_without_a_report_is_tried_once_more_then_its_task_is_dropped(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "Done! The PR is up."
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "worker"]
    assert d.run["tasks"]["a"]["final"] == {"state": "dropped", "reason": "the worker agent ended without a usable report, twice", "at": world.clock.t}


def test_a_worker_whose_pr_line_goes_on_past_the_url_still_has_its_pr_taken_through_to_merge(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: world.open_pr(call).replace("\nchecks=", " (head abc123)\nchecks=", 1)
    d = world.drive(world.driver())
    assert d.run["tasks"]["a"]["pr"] == 1
    assert world.final(d) == {"a": "merged"}


def test_a_worker_whose_pr_line_names_no_number_has_its_task_dropped_and_the_run_goes_on(world):
    world.plan(("a",), ("b",))
    world.runner.behaviours["worker"] = [lambda call: "pr=see the branch\nchecks=abc123", world.open_pr]
    d = world.drive(world.driver())
    assert d.run["tasks"]["a"]["final"]["reason"] == "the worker's report names no PR number: pr=see the branch"
    assert world.final(d) == {"a": "dropped", "b": "merged"}


def move_on_main(world, slug, src, dst):
    world.on_main(lambda p: (p / f"{world.data}/tasks/{src}/{slug}.md").rename(p / f"{world.data}/tasks/{dst}/{slug}.md"),
                  f"{slug} to {dst}")


def stops_for_re_planning(world, slug, leave=None):
    """A worker that claims, branches as `sdd start --branch` does, and stops; `leave` is uncommitted work it leaves behind."""
    def worker(call):
        move_on_main(world, slug, "todo", "in-progress")
        branch_off_main(call.cwd, slug)
        if leave:
            (world.at(call.cwd) / "draft.txt").write_text(leave)
        return "stopped=needs re-planning: it overlaps a"
    return worker


def finish_running_worker(world, d, slug, call):
    world.ends(d.run["tasks"][slug]["agent"], world.push_pr(call))


def test_a_task_whose_worker_stopped_for_re_planning_is_taken_again_by_the_run_once_main_releases_it(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours["worker"] = [world.open_pr, stops_for_re_planning(world, "c"), world.open_pr]
    d = world.driver(concurrency=2, budget={"tasks": 2})
    d.tick()
    world.clock.t += 1
    d.tick()  # drops c before a refresh has seen its claim: the run's view still has it ready
    assert d.run["tasks"]["c"]["final"]["state"] == "dropped" and "skipped" not in d.run
    assert "`sdd release c`: this run takes it again" in world.pings.sent[-1]
    assert not branch_exists(world.repo, "c") and d.run["tasks"]["c"]["kept"] is None  # nothing main lacks: not an attempt
    assert world.runner.roles() == ["worker", "worker", "review"]

    move_on_main(world, "c", "in-progress", "todo")
    world.drive(d)
    assert world.final(d) == {"a": "merged", "c": "merged"} and d.run["picked"] == 2
    assert any(n["text"] == "c: re-planned on main and ready again: the run takes it again" for n in d.run["notices"])
    row = next(r for r in d.store.read("status.json")["done"] if r["slug"] == "c")
    assert row["picked"] == 1_000_000.0 and [a["role"] for a in row["agents"]] == ["worker", "worker", "review"]
    assert [e["reason"] for e in row["earlier"]] == ["worker stopped: needs re-planning: it overlaps a"]


def test_a_task_released_on_main_while_in_flight_stays_dropped_until_its_prerequisites_change(world):
    world.plan(("a",), ("c",))

    def claims(call):
        move_on_main(world, "c", "todo", "in-progress")
        return "RUNNING"

    world.runner.behaviours["worker"] = [world.runs_on, claims, world.open_pr]
    d = world.driver(concurrency=2)
    for _ in range(2):  # the second refresh sees c claimed
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    move_on_main(world, "c", "in-progress", "todo")
    d.tick()
    assert d.run["tasks"]["c"]["final"]["reason"] == "the task was moved out of in-progress or removed on main by someone else"
    assert world.runner.roles() == ["worker", "worker"]

    world.on_main(lambda p: sdd("dep", "add", "c", "a", cwd=p), "c after a")
    finish_running_worker(world, d, "a", world.runner.calls[0])
    world.drive(d)
    assert world.final(d) == {"a": "merged", "c": "merged"}
    assert [c.role for c in world.runner.calls if "Task c," in c.prompt] == ["worker", "worker", "review"]


def test_a_task_released_and_re_planned_in_one_push_while_in_flight_is_taken_again_once_its_new_prerequisite_is_done(world):
    world.plan(("c",), ("p",))
    claim_on_main(world, "p")  # someone else's
    world.runner.behaviours["worker"] = [world.runs_on, world.open_pr]
    d = world.driver(slugs=["c"])
    for _ in range(2):  # the second refresh sees c claimed
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    world.on_main(lambda p: ((p / "docs/tasks/in-progress/c.md").rename(p / "docs/tasks/todo/c.md"), sdd("dep", "add", "c", "p", cwd=p)), "re-plan c")
    world.until_blocked(d)
    assert world.pings.sent[0].endswith("; this run takes it again once it is ready, if it is still going")
    first, held, again = d.run["blocked"]["holds"]["c"]
    assert first == f"it was dropped: {d.run['tasks']['c']['final']['reason']}" and held.startswith("prerequisite p is in-progress")
    assert again == "this run takes it again once that clears, if it is still going"

    world.finish_on_main("p")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"c": "merged"}


DROPPED_C = "it was dropped: worker stopped: needs re-planning: it overlaps a"


@pytest.mark.parametrize("settings", [{}, {"targets": ["t"]}], ids=["every task", "target"])
def test_a_dropped_task_released_with_new_needs_blocks_the_run_naming_them_and_the_add_that_takes_it_again(world, settings):
    world.plan(("c",), ("t", "--after", "c"))
    world.runner.behaviours["worker"] = [stops_for_re_planning(world, "c"), lambda call: "RUNNING"]
    d = world.until_blocked(world.driver(**settings))

    def release_with_needs(p):
        text = (p / "docs/tasks/in-progress/c.md").read_text()
        (p / "docs/tasks/todo/c.md").write_text(text.replace("\nafter:", "\nneeds: [secret]\nafter:", 1))
        (p / "docs/tasks/in-progress/c.md").unlink()

    world.on_main(release_with_needs, "release c, which needs a secret")
    world.tick_until(d, world.clock.t + 3 * so.REFRESH_SECONDS)
    assert d.run["blocked"]["holds"]["c"] == [DROPPED_C, "needs secret", "`sdd orchestrate add c --run state` has this run take it again"]
    assert world.runner.roles() == ["worker"]

    add(d, "c")
    d.tick()
    assert world.runner.roles() == ["worker", "worker"]


def test_a_released_task_whose_branch_is_checked_out_elsewhere_blocks_the_run_with_an_alert_saying_so(world):
    world.plan(("c",))
    world.runner.behaviours["worker"] = [stops_for_re_planning(world, "c", leave="draft"), lambda call: "RUNNING"]
    d = world.until_blocked(world.driver())
    elsewhere = world.tmp / "elsewhere"
    vcs(world.repo).worktree_add(str(elsewhere), branch="c")
    move_on_main(world, "c", "in-progress", "todo")
    world.tick_until(d, world.clock.t + 2 * so.REFRESH_SECONDS)
    first, why, again = d.run["blocked"]["holds"]["c"]
    assert first == DROPPED_C and why.startswith(f"waits for you: its branch c is checked out in {elsewhere}")
    assert again == "this run takes it again once that clears, if it is still going"


def test_a_released_task_only_a_paused_target_waits_on_blocks_the_run_with_an_alert_saying_so(world):
    world.plan(("c",), ("t", "--after", "c"))
    world.runner.behaviours["worker"] = [stops_for_re_planning(world, "c"), lambda call: "RUNNING"]
    d = world.until_blocked(world.driver(targets=["t"], replan_limit=0))

    def split(p):
        (p / "docs/tasks/in-progress/c.md").rename(p / "docs/tasks/todo/c.md")
        sdd("new", "n", "--title", "N", cwd=p)
        sdd("dep", "add", "t", "n", cwd=p)

    world.on_main(split, "split c")
    world.tick_until(d, world.clock.t + 2 * so.REFRESH_SECONDS)
    assert d.run["blocked"]["holds"]["c"] == [DROPPED_C, "target t, which waits on it, is paused",
                                              "this run takes it again once that clears, if it is still going"]


@pytest.mark.parametrize("data", ["in the repo", "elsewhere", "local"])
def test_a_task_dropped_right_after_its_claim_is_told_to_be_released_not_added_and_is_taken_again_once_it_is(world, monkeypatch, data):
    world.plan(("c",))
    local = world.tmp / "data/tasks"

    def move(src, dst):
        if data == "local":
            (local / src / "c.md").rename(local / dst / "c.md")
        else:
            move_on_main(world, "c", src, dst)

    def stops(call):
        move("todo", "in-progress")
        return "stopped=needs re-planning: it overlaps a"

    if data == "local":
        pull(world.repo)
        for f in (world.repo / "docs").files():
            vcs(world.repo).copy_file(str(world.repo / "docs" / f), str(world.tmp / "data" / f))
        vcs(world.repo).set_local_config("sdd.root", str(world.tmp / "data"))
    world.runner.behaviours["worker"] = [stops, lambda call: "RUNNING"]
    d = world.driver()
    if data == "elsewhere":
        monkeypatch.setattr(d, "data_rel", lambda: None)
    d.tick()
    world.clock.t += 1
    d.tick()  # before a refresh has seen the claim
    assert "`sdd release c`: this run takes it again" in world.pings.sent[0]
    assert blocked_alerts(d) == [BLOCKED + f"  c: {DROPPED_C}"] and world.runner.roles() == ["worker"]

    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    move("in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert world.runner.roles() == ["worker", "worker"]


@pytest.mark.parametrize("data", ["elsewhere", "local"])
def test_a_refresh_with_a_task_at_work_goes_through_when_the_data_is_outside_the_repo(world, monkeypatch, data):
    world.plan(("c",))
    if data == "local":
        pull(world.repo)
        for f in (world.repo / "docs").files():
            vcs(world.repo).copy_file(str(world.repo / "docs" / f), str(world.tmp / "data" / f))
        vcs(world.repo).set_local_config("sdd.root", str(world.tmp / "data"))
    world.runner.behaviours["worker"] = [lambda call: "RUNNING"]
    d = world.driver()
    if data == "elsewhere":
        monkeypatch.setattr(d, "data_rel", lambda: None)
    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert world.runner.roles() == ["worker"] and not world.pings.sent


def test_a_task_dropped_before_its_claim_is_taken_again_once_added_which_its_notice_and_the_alert_name(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = [lambda call: "Done!", lambda call: "Done!", world.open_pr]
    d = world.until_blocked(world.driver(budget={"tasks": 1}))
    how = "`sdd orchestrate add a --run state` has this run take it again"
    dropped = "dropped: the worker agent ended without a usable report, twice"
    assert world.pings.sent[0] == f"a: {dropped}; {how}" and blocked_alerts(d) == [BLOCKED + f"  a: it was {dropped}; {how}"]
    world.tick_until(d, world.clock.t + 3 * so.REFRESH_SECONDS)
    assert world.runner.roles() == ["worker", "worker"]

    add(d, "a")
    world.drive(d)
    assert added_notices(d) == ["added a"]  # a retake isn't a new pick: the spent budget doesn't keep it from starting
    assert "a: added by you: the run takes it again" in texts(d) and world.final(d) == {"a": "merged"}


def test_a_released_task_no_target_waits_on_any_more_blocks_the_run_naming_the_add_that_takes_it_again(world):
    world.plan(("t",), ("u",))
    claim_on_main(world, "u")  # someone else's
    world.runner.behaviours["worker"] = [stops_for_re_planning(world, "t"), world.open_pr]
    d = world.until_blocked(world.driver(targets=["t"]))
    move_on_main(world, "t", "in-progress", "todo")
    d.store.update_control(lambda c: c.update(targets=["u"]))
    assert not d.tick()
    assert d.run["blocked"]["holds"]["t"] == ["it was dropped: worker stopped: needs re-planning: it overlaps a",
                                              "`sdd orchestrate add t --run state` has this run take it again"]
    add(d, "t")
    world.clock.t += 1
    world.drive(d)
    assert world.final(d) == {"t": "merged"}


def test_a_task_lost_to_a_claim_that_never_lands_is_taken_again_once_that_claim_is_gone_but_only_once_in_a_row(world):
    world.plan(("a",))

    def loses_to_a_claim(call):
        vcs(world.repo).push("origin", "refs/remotes/origin/main:refs/heads/claim/a")
        return "taken=another session is claiming it"

    world.runner.behaviours["worker"] = [loses_to_a_claim, lambda call: "taken=no claim to be seen", world.open_pr]
    d = world.until_blocked(world.driver())
    world.tick_until(d, world.clock.t + 3 * so.REFRESH_SECONDS)
    assert world.runner.roles() == ["worker"]  # the claim is still there

    vcs(world.repo).push("origin", ":refs/heads/claim/a")
    world.drive(d)
    assert "a: the claim it was lost to is gone: the run takes it again" in texts(d)
    assert blocked_alerts(d)[-1] == (BLOCKED + "  a: claimed by another run or session: no claim to be seen; "
                                     "`sdd orchestrate add a --run state` has this run take it again")
    world.tick_until(d, world.clock.t + 3 * so.REFRESH_SECONDS)
    assert world.runner.roles() == ["worker", "worker"]
    add(d, "a")
    world.drive(d)
    assert world.final(d) == {"a": "merged"}


def resumes(world, seen):
    """A worker resuming an earlier attempt: notes where it starts, claims on main, merges main into the branch, builds."""
    def worker(call):
        slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
        seen.update(branch=vcs(call.cwd).symbolic_ref("HEAD"), head=sha(call.cwd), prompt=call.prompt)
        move_on_main(world, slug, "todo", "in-progress")
        vcs(call.cwd).fetch("origin")
        world.backend.merge(vcs(call.cwd), "refs/remotes/origin/main", "Merge origin/main")
        return world.push_pr(call) + "\nresumed=kept: the draft fits the task"
    return worker


def remote_ref(world, ref):
    return vcs(world.remote).rev_parse(ref, check=False) or ""


def test_a_dropped_tasks_uncommitted_work_is_kept_on_its_branch_and_its_retake_resumes_from_it(world):
    world.plan(("a",), ("c",))
    seen = {}
    world.runner.behaviours["worker"] = [world.runs_on, stops_for_re_planning(world, "c", leave="half done\n"), resumes(world, seen)]
    d = world.driver(concurrency=2)
    d.tick()
    world.clock.t += 1
    d.tick()
    reason = "worker stopped: needs re-planning: it overlaps a"
    head = sha(world.repo, "refs/heads/c")
    assert subject(world.repo, head) == f"WIP: uncommitted work of the dropped attempt ({reason})"
    assert shown(world.repo, head, "draft.txt") == "half done"
    assert not world.at(d.worktree("c")).exists() and not remote_ref(world, "refs/heads/c")  # a WIP commit stays local by default
    assert d.run["tasks"]["c"]["kept"] == {"branch": "c", "head": head, "commits": 1, "wip": True, "pushed": None, "pr": None}
    assert world.pings.sent[-1] == (f"c: dropped: {reason}; work kept on branch c (1 commit, WIP; local only); "
                                    "`sdd orchestrate add c --run state` shows what taking it back would do; `sdd release c` re-plans it, "
                                    "and the retake resumes from the branch: this run's when it is ready, if it is still going, or a new run's")

    move_on_main(world, "c", "in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert (seen["branch"], seen["head"]) == ("c", head)
    assert sha(world.repo, "refs/sdd/attempts/c/1") == head
    lines = seen["prompt"].splitlines()
    assert lines[1].startswith(f"It resumes an earlier attempt (role-worker.md, \"Resuming an earlier attempt\"): the worktree is on branch c at {head[:12]}, "
                               "kept as refs/sdd/attempts/c/1 too; its 1 commit(s) not on origin/main")
    assert f"That attempt ended (dropped): {reason}" in lines and any(line.startswith("A WIP commit holds") for line in lines)
    assert lines[-1].startswith("Merge origin/main into the branch (never rebase)")
    assert not any("waits for you" in p for p in world.pings.sent)

    finish_running_worker(world, d, "a", world.runner.calls[0])
    world.drive(d)
    assert world.final(d) == {"a": "merged", "c": "merged"}
    assert "resumed=kept: the draft fits the task" in d.run["tasks"]["c"]["report"]
    assert "resumed=kept: the draft fits the task" in d.store.read_text("report.md")


def commits_then_stops(world, slug):
    """A worker that claims, branches, commits `part one`, leaves `draft.txt` uncommitted and stops."""
    def worker(call):
        stops_for_re_planning(world, slug, leave="half done\n")(call)
        (world.at(call.cwd) / "done.txt").write_text("done\n")
        vcs(call.cwd).commit_all("part one", "done.txt")
        return "stopped=needs re-planning"
    return worker


@pytest.mark.parametrize("policy", ["committed", "all", "none"])
def test_a_drop_pushes_the_branchs_commits_and_its_wip_commit_only_as_the_run_says(world, policy):
    world.plan(("c",))
    world.runner.behaviours["worker"] = [commits_then_stops(world, "c")]
    d = world.driver(push_dropped=policy)
    d.tick()
    world.clock.t += 1
    d.tick()
    head = sha(world.repo, "refs/heads/c")
    committed = sha(world.repo, "refs/heads/c~1")
    assert remote_ref(world, "refs/heads/c") == {"committed": committed, "all": head, "none": ""}[policy]
    where = {"committed": f"pushed up to {committed[:12]}, the WIP commit local only", "all": "pushed", "none": "local only"}[policy]
    assert any(f"work kept on branch c (2 commits, WIP; {where})" in p for p in world.pings.sent)


def test_a_stopped_run_keeps_its_tasks_uncommitted_work_on_their_branch(world):
    world.plan(("c",))

    def leaves_work(call):
        world.runs_on(call)
        (world.at(call.cwd) / "draft.txt").write_text("half done\n")
        return "RUNNING"

    world.runner.behaviours["worker"] = [leaves_work]
    d = world.driver()
    d.tick()
    d.store.update_control(lambda c: c.update(stop_now=True))
    d.tick()
    assert d.run["tasks"]["c"]["final"]["state"] == "stopped" and not world.at(d.worktree("c")).exists()
    assert subject(world.repo, "refs/heads/c") == (
        "WIP: uncommitted work of the dropped attempt (the run stopped before this task's next step)")


def pushed_branch(world, slug, text):
    """A branch of an earlier attempt with one commit, pushed from another clone."""
    pull(world.planner)
    planner = world.planner.vcs
    planner.switch_create(slug)
    (world.planner / f"{slug}-{text}.txt").write_text(text)
    commit(world.planner, text)
    push_head(world.planner)
    head = sha(world.planner)
    planner.switch_create("main", "refs/remotes/origin/main", force=True)
    return head


def test_a_task_whose_branch_is_only_on_the_remote_is_resumed_from_it_and_its_archive_is_pushed(world):
    world.plan(("c",))
    head = pushed_branch(world, "c", "remote work")
    seen = {}
    world.runner.behaviours["worker"] = [resumes(world, seen)]
    d = world.drive(world.driver())
    assert (seen["branch"], seen["head"]) == ("c", head)
    assert remote_ref(world, "refs/sdd/attempts/c/1") == head == sha(world.repo, "refs/sdd/attempts/c/1")
    assert "That attempt ended" not in seen["prompt"]  # no run here had it
    assert world.final(d) == {"c": "merged"}


CLOSED_PR_1 = "Its PR #1 was closed without merging: open a new one; the old one keeps the reviews it had."


def test_a_resume_no_run_here_recorded_finds_the_branchs_closed_pr_on_the_host(world):
    world.plan(("c",))
    pushed_branch(world, "c", "remote work")
    world.fake.pr_create("main", "c", "C", "")
    world.fake.close(1)
    seen = {}
    world.runner.behaviours["worker"] = [resumes(world, seen)]
    d = world.drive(world.driver())
    assert CLOSED_PR_1 in seen["prompt"].splitlines()
    assert world.final(d) == {"c": "merged"}


@pytest.mark.parametrize("prs, host, line", [
    (["closed", "closed"], "up", "Its PR #2 was closed without merging: open a new one; the old one keeps the reviews it had."),
    (["open", "closed"], "up", "Its PR #1 is still open on the branch: push to it and report it as pr=, without opening another."),
    (["merged"], "up", None),
    (["closed"], "refuses", None),
])
def test_the_pr_looked_up_for_a_resume_is_the_open_one_else_the_last_closed_and_none_if_refused(world, monkeypatch, prs, host, line):
    world.plan(("c",))
    head = pushed_branch(world, "c", "earlier work")
    for number in range(1, len(prs) + 1):
        world.fake.pr_create("main", "c", "C", "")
        world.fake.close(number)
    for number, state in enumerate(prs, 1):
        world.fake.prs[number]["state"] = state
    if host == "refuses":
        def refuse(*args):
            raise Error("no such option")
        monkeypatch.setattr(world.fake, "pr_find", refuse)
    lines = world.driver().resume_lines("c", head, "refs/sdd/attempts/c/1", None)
    assert [x for x in lines if "PR #" in x] == ([line] if line else [])


def test_a_resume_whose_pr_lookup_finds_the_host_out_of_reach_is_picked_once_it_is_back(world):
    world.plan(("c",))
    pushed_branch(world, "c", "remote work")
    world.fake.pr_create("main", "c", "C", "")
    world.fake.close(1)
    seen = {}
    world.runner.behaviours["worker"] = [resumes(world, seen)]
    world.fake.outage("pr_find")
    d = world.driver()
    d.tick()
    assert not world.runner.calls
    world.fake.restore()
    world.drive(d)
    assert CLOSED_PR_1 in seen["prompt"].splitlines()


def test_a_task_whose_local_and_pushed_branches_diverged_waits_for_the_user(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # a keeps the run going
    remote = pushed_branch(world, "c", "remote work")
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.branch_force("c", "refs/remotes/origin/main")
    other = world.tmp / "other"
    repo.worktree_add(str(other), branch="c")
    (other / "local.txt").write_text("local work\n")
    commit(other, "local work")
    local = sha(other)
    d = world.driver(concurrency=2)
    d.tick()
    assert world.pings.sent[-1].startswith(f"c: waits for you: its branch c is checked out in {other}: ")

    repo.worktree_remove(str(other), force=False)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert world.pings.sent[-1].startswith(f"c: waits for you: its branch c diverged: {local[:12]} here, {remote[:12]} on origin: ")
    assert not any("Task c," in c.prompt for c in world.runner.calls)
    assert sha(world.repo, "refs/heads/c") == local


def test_a_resume_pushes_the_archive_of_its_head_only_up_to_what_the_drop_pushed(world):
    world.plan(("a",), ("c",))
    seen = {}
    world.runner.behaviours["worker"] = [world.runs_on, commits_then_stops(world, "c"), resumes(world, seen)]
    d = world.driver(concurrency=2)
    d.tick()
    world.clock.t += 1
    d.tick()
    head, committed = (sha(world.repo, ref) for ref in ("refs/heads/c", "refs/heads/c~1"))
    move_on_main(world, "c", "in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert seen["head"] == head == sha(world.repo, "refs/sdd/attempts/c/1")
    assert remote_ref(world, "refs/sdd/attempts/c/1") == committed


def test_a_run_waiting_on_the_user_for_a_task_leaves_it_alone_once_another_run_here_took_it(world):
    world.plan(("a",), ("c",))
    other = world.tmp / "other"
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(str(other), "refs/remotes/origin/main", branch="c")
    # c's worker is still reading its brief: not claimed, its worktree still detached.
    world.runner.behaviours["worker"] = lambda call: world.runs_on(call) if "Task a," in call.prompt else "RUNNING"
    first = world.driver(run="first", concurrency=2)
    first.tick()
    assert first.run["obstructed"]["c"].startswith(f"its branch c is checked out in {other}")

    repo.worktree_remove(str(other), force=False)
    second = world.driver(run="second", slugs=["c"])
    second.tick()
    wt = second.worktree("c")
    assert second.run["tasks"]["c"]["agent"] and world.at(wt).is_dir()
    assert not branch_exists(world.repo, "c")  # nothing main lacks: not an attempt
    pings = len(world.pings.sent)
    world.clock.t += so.REFRESH_SECONDS + 1
    first.tick()
    assert first.run["elsewhere"] == {"c": "worked on by run second"} and "c" not in first.run["obstructed"]
    assert not any("waits for you" in p for p in world.pings.sent[pings:])
    assert world.at(wt).is_dir() and [c.cwd for c in world.runner.calls if "Task c," in c.prompt] == [wt]


def picking_at_once(world, monkeypatch, at):
    """Runs `first` (over a and c, a keeps it going) and `second` (over c) here, with all of second's pass run while first's
    pick of c is at step `at`."""
    world.plan(("a",), ("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    first, second = world.driver(run="first", concurrency=2), world.driver(run="second", slugs=["c"])
    step, interleaved = getattr(first, at), []

    def interleave(slug):
        if slug == "c" and not interleaved:
            interleaved.append(second.tick())
        return step(slug)

    def bounded(d):
        pick, picks = d.pick, []

        def counted():
            picks.append(pick())
            assert picks.count("c") < 5, f"run {d.name} keeps picking c"
            return picks[-1]
        return counted

    monkeypatch.setattr(first, at, interleave)
    for d in (first, second):
        monkeypatch.setattr(d, "pick", bounded(d))
    first.tick()
    assert interleaved
    return first, second


@pytest.mark.parametrize("at, taker, other", [
    ("claimed_elsewhere", "second", "first"),  # first hasn't saved its pick yet: second takes c, first's look sees it
    ("run_elsewhere", "first", "second"),  # first saved its pick: second's look sees it
])
def test_two_runs_here_picking_a_task_at_once_never_both_work_on_it(world, monkeypatch, at, taker, other):
    runs = dict(zip(("first", "second"), picking_at_once(world, monkeypatch, at)))
    assert runs[taker].run["tasks"]["c"]["agent"] and "c" not in runs[taker].run.get("elsewhere", {})
    assert "c" not in runs[other].run["tasks"] and runs[other].run["elsewhere"] == {"c": f"worked on by run {taker}"}
    assert "picking" not in runs[other].run
    assert [c.cwd for c in world.runner.calls if "Task c," in c.prompt] == [runs[taker].worktree("c")]


def test_a_task_another_run_here_lets_go_before_its_claim_is_taken_by_the_run_that_gave_way(world, monkeypatch):
    first, second = picking_at_once(world, monkeypatch, "claimed_elsewhere")
    second.drop("c", "the agent stalled")
    second.save()
    world.clock.t += so.REFRESH_SECONDS + 1
    first.tick()
    assert first.run["tasks"]["c"]["agent"] and "c" not in first.run["elsewhere"]
    assert [c.cwd for c in world.runner.calls if "Task c," in c.prompt][-1] == first.worktree("c")


def test_a_pushed_attempt_that_cant_be_fetched_isnt_taken_for_no_attempt(world, monkeypatch):
    world.plan(("c",))
    d = world.driver()
    pushed_branch(world, "c", "remote work")
    vcs(world.repo).update_ref("refs/remotes/origin/c/x", sha(world.repo))  # refs/remotes/origin/c can't be written now
    # The look is tried once: the next refresh is its retry, and a real wait would stall the loop.
    monkeypatch.setenv("SDD_RETRY_SECONDS", "30")
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail(f"slept {s}s outside the driver's sleep"))
    with pytest.raises(VcsError, match="cannot lock ref"):
        d.resume_point("c", act=False)


def test_a_pick_whose_look_at_an_earlier_attempt_fails_looks_again_at_the_next_refresh(world, monkeypatch):
    world.plan(("a",), ("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(concurrency=2)
    head = pushed_branch(world, "c", "remote work")
    look, failed = d.remote_head, []

    def locked_once(slug):
        if slug == "c" and not failed:
            failed.append(slug)
            raise so.Failure(["git", "fetch"], "error: cannot lock ref 'refs/remotes/origin/c'")
        return look(slug)

    monkeypatch.setattr(d, "remote_head", locked_once)
    d.tick()
    assert d.run["obstructed"] == {"c": "its earlier attempt couldn't be looked at: `git fetch` failed:"} and "c" not in d.run.get("skipped", {})
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["tasks"]["c"]["agent"] and sha(d.worktree("c")) == head


def test_a_driver_that_dies_looking_at_a_retake_takes_it_again_after_a_restart(world, monkeypatch):
    world.plan(("a",), ("c",))
    seen = {}
    world.runner.behaviours["worker"] = [world.runs_on, stops_for_re_planning(world, "c", leave="half done\n"), resumes(world, seen)]
    d = world.driver(concurrency=2)
    d.tick()
    world.clock.t += 1
    d.tick()
    dropped = d.run["tasks"]["c"]
    move_on_main(world, "c", "in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1

    def dies(slug, act=True, choice=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(d, "resume_point", dies)
    with pytest.raises(KeyboardInterrupt):
        d.tick()
    again = world.make_driver()
    again.resume()
    assert again.run["tasks"]["c"] == dropped and "picking" not in again.run
    again.tick()
    assert seen["head"] == dropped["kept"]["head"] and again.run["tasks"]["c"]["agent"]


@pytest.mark.parametrize("dies", ["starting its worker", "after starting its worker"])
def test_a_driver_that_dies_once_its_pick_has_a_worktree_finds_the_task_after_a_restart(world, monkeypatch, dies):
    world.plan(("c",))
    started = []

    def worker(call):
        if dies == "starting its worker" and not started:
            started.append(None)
            raise KeyboardInterrupt
        started.append(call.cwd)
        return "RUNNING"

    def after(*args):
        raise KeyboardInterrupt

    world.runner.behaviours["worker"] = worker
    d = world.driver()
    if dies == "after starting its worker":
        monkeypatch.setattr(d, "write_status", after)
    with pytest.raises(KeyboardInterrupt):
        d.tick()
    again = world.make_driver()
    again.resume()
    again.tick()
    assert [cwd for cwd in started if cwd] == [d.worktree("c")] and again.run["tasks"]["c"]["agent"]
    # A worker that never started isn't a failed attempt.
    assert not again.run["tasks"]["c"]["attempts"] and len(again.run["tasks"]["c"]["agents"]) == 1
    assert not any("waits for you" in p for p in world.pings.sent)


@pytest.mark.parametrize("worker", ["still running", "ended"])
def test_a_driver_that_dies_before_saving_the_worker_it_started_doesnt_start_a_second(world, monkeypatch, worker):
    world.plan(("c",))
    if worker == "still running":
        world.runner.behaviours["worker"] = lambda call: "RUNNING"
    start = world.runner.start

    def start_then_die(*args, **kwargs):
        start(*args, **kwargs)
        raise KeyboardInterrupt

    d = world.driver()
    with monkeypatch.context() as m:
        m.setattr(world.runner, "start", start_then_die)
        with pytest.raises(KeyboardInterrupt):
            d.tick()
    again = world.make_driver()
    again.resume()
    if worker == "still running":
        again.tick()
        assert again.run["tasks"]["c"]["agent"]["pid"] in world.runner.running
    else:
        world.drive(again)
        assert world.final(again) == {"c": "merged"}
    assert world.runner.roles().count("worker") == 1


@pytest.mark.parametrize("pid_saved", [True, False])
def test_a_restart_leaves_the_worktree_of_its_pick_to_the_worker_a_dead_run_left_in_it(world, monkeypatch, pid_saved):
    world.plan(("c",))
    d = world.driver()
    add = d.vcs.worktree_add

    def add_then_die(*args, **kwargs):
        add(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(d.vcs, "worktree_add", add_then_die)
    with pytest.raises(KeyboardInterrupt):
        d.tick()
    other = world.driver(run="other", slugs=["c"])
    # This process stands for the worker: the other run's driver is gone, the worker it started isn't.
    other.new_task("c", other.worktree("c"))["agent"] = {"pid": os.getpid() if pid_saved else None, "session": "s"}
    other.run["pid"] = None
    other.save()
    again = world.make_driver()
    monkeypatch.setattr(again.runner, "find", lambda session: os.getpid())
    again.resume()
    assert again.vcs.is_dir(again.worktree("c"))


def dies_as_it_starts(world, monkeypatch, d, role):
    """Ticks the run until its driver dies about to start its `role` agent, whose process then never exists."""
    start = world.runner.start

    def die(prompt, *args, **kwargs):
        if role_of(prompt) == role:
            raise KeyboardInterrupt
        return start(prompt, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(world.runner, "start", die)
        with pytest.raises(KeyboardInterrupt):
            for _ in range(10):
                d.tick()
                world.clock.t += so.REFRESH_SECONDS + 1


def test_a_fix_round_that_never_started_keeps_the_lines_it_carried(world, monkeypatch):
    world.plan(("c",))
    hold = "hold=f1: whether to drop the old API"
    world.runner.behaviours.update(review=world.review("0/0/1/0", extra=f"\n{hold}"), fix=lambda call: "RUNNING")
    d = world.driver()
    while "review" not in world.runner.roles():
        d.tick()
    d.run["tasks"]["c"]["inbox"].append("merge origin/main into the branch")
    dies_as_it_starts(world, monkeypatch, d, "fix")
    again = world.make_driver()
    again.resume()
    again.tick()
    prompt = world.runner.calls[-1].prompt.splitlines()
    assert world.runner.calls[-1].role == "fix" and hold in prompt and "merge origin/main into the branch" in prompt


def test_a_triage_that_never_started_leaves_the_step_its_triage(world, monkeypatch):
    world.plan(("c",))
    world.host.wait = True
    world.runner.behaviours["triage"] = lambda call: "RUNNING"
    d = world.driver()
    while not world.requested():
        d.tick()
    monkeypatch.setattr(world.host, "pr_state", lambda *args: "nonsense")
    dies_as_it_starts(world, monkeypatch, d, "triage")
    again = world.make_driver()
    again.resume()
    again.tick()
    assert world.runner.roles()[-1] == "triage" and world.final(again) == {"c": None}


def test_a_triage_of_a_failed_reap_that_never_started_still_runs(world, monkeypatch):
    world.plan(("c",))
    world.runner.behaviours["triage"] = lambda call: "RUNNING"
    d = world.driver()

    def fails(*args):
        raise so.Failure(["git", "reset"], "no")

    monkeypatch.setattr(d, "handle_worker", fails)
    dies_as_it_starts(world, monkeypatch, d, "triage")
    again = world.make_driver()
    again.resume()
    again.tick()
    assert world.runner.roles() == ["worker", "triage"]


@pytest.mark.parametrize("worker", ["still running", "gone"])
def test_a_dead_runs_lock_stays_while_the_agent_it_never_saved_the_pid_of_runs(world, monkeypatch, worker):
    world.plan(("a",))
    world.runner.behaviours["review"] = lambda call: "RUNNING"
    one = world.driver("one", slugs=["a"])
    for _ in range(2):
        one.tick()
    one.run["pid"] = one.run["tasks"]["a"]["agent"]["pid"] = None
    one.save()
    two = world.make_driver("two")
    # This process stands for the agent.
    monkeypatch.setattr(two.runner, "find", lambda session: os.getpid() if worker == "still running" else None)
    assert two.lock_left(f"{so.socket.gethostname()}:one", "a") == (worker == "gone")


def test_a_pick_left_by_a_dead_driver_doesnt_hide_the_run_working_on_the_task(world, monkeypatch):
    world.plan(("a",), ("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    second = world.driver(run="second", slugs=["c"])
    second.tick()
    world.clock.t += 1
    dead = world.driver(run="dead", slugs=["c"])

    def dies(slug):
        raise KeyboardInterrupt

    monkeypatch.setattr(dead, "run_elsewhere", dies)
    with pytest.raises(KeyboardInterrupt):
        dead.tick()
    state = dead.store.read("run.json")  # as the driver saved it before it died: picking c
    assert state["picking"] == "c"
    dead.store.write("run.json", {**state, "pid": None})
    first = world.driver(run="first", concurrency=2)  # a keeps it going
    first.tick()
    assert first.run["elsewhere"] == {"c": "worked on by run second"} and "c" not in first.run["tasks"]

    second.drop("c", "the agent stalled")
    second.save()
    world.clock.t += so.REFRESH_SECONDS + 1
    first.tick()  # the dead driver's pick holds nothing
    assert first.run["tasks"]["c"]["agent"]


def test_a_going_runs_record_of_a_task_that_a_newer_run_ended_doesnt_hold_it(world):
    world.plan(("c",))
    old = world.driver(run="old", slugs=["c"])
    old.new_task("c", old.worktree("c"))
    old.save()
    first = world.driver(run="first")
    assert first.run_elsewhere("c") == "worked on by run old"
    world.clock.t += 1
    newer = world.driver(run="newer", slugs=["c"])
    newer.new_task("c", newer.worktree("c"))["final"] = {"state": "dropped", "reason": "the agent stalled", "at": world.clock()}
    newer.save()
    assert first.run_elsewhere("c") is None


def test_a_remote_out_of_reach_while_the_run_looks_again_at_a_task_waiting_on_the_user_is_the_runs_wait_not_the_users(world, monkeypatch):
    world.plan(("a",), ("c",))
    other = world.tmp / "other"
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(str(other), "refs/remotes/origin/main", branch="c")
    world.runner.behaviours["worker"] = world.runs_on
    d = world.driver(concurrency=2)
    d.tick()
    why = d.run["obstructed"]["c"]

    ls_remote = d.vcs.ls_remote

    def out_of_reach(remote, *patterns, retry=True):
        if "refs/heads/c" in patterns:
            raise VcsError("git ls-remote failed", "fatal: Could not resolve host: example.com", ["git", "ls-remote"])
        return ls_remote(remote, *patterns, retry=retry)

    monkeypatch.setattr(d.vcs, "ls_remote", out_of_reach)
    repo.worktree_remove(str(other), force=False)
    pings = len(world.pings.sent)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["obstructed"]["c"] == why and d.run["unreachable"]
    assert [p for p in world.pings.sent[pings:] if p.startswith("c:")] == []


def test_a_worktree_left_at_the_tasks_path_on_its_branch_is_reused_with_its_uncommitted_work_committed_first(world):
    world.plan(("c",))
    d = world.driver()
    wt = d.worktree("c")
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(wt, "refs/remotes/origin/main", branch="c")
    assert d.resume_point("c", act=False) == (None, None) and world.at(wt).is_dir() and branch_exists(world.repo, "c")
    (world.at(wt) / "done.txt").write_text("done\n")
    commit(wt, "part one")
    part = sha(wt)
    (world.at(wt) / "draft.txt").write_text("half done\n")
    assert d.resume_point("c", act=False) == ({"head": part, "reuse": True}, None)
    assert vcs(wt).status_porcelain().strip() == "?? draft.txt"  # a look alone changes nothing

    seen = {}
    world.runner.behaviours["worker"] = [resumes(world, seen)]
    world.drive(d)
    assert seen["branch"] == "c" and sha(world.repo, f"{seen['head']}~1") == part
    assert subject(world.repo, seen["head"]) == (
        f"{so.WIP_SUBJECT} (left uncommitted in its worktree, found at the retake)")
    assert world.final(d) == {"c": "merged"}


def test_uncommitted_work_in_a_reused_worktree_behind_its_pushed_head_waits_once_for_the_user_to_bring_it_onto_that_head(world):
    world.plan(("a",), ("c",))
    pushed_branch(world, "c", "part one")
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(concurrency=2)
    wt = d.worktree("c")
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(wt, "refs/remotes/origin/c", branch="c")
    world.planner.vcs.switch_create("c", "refs/remotes/origin/c", force=True)
    (world.planner / "c-part one.txt").write_text("part two\n")
    commit(world.planner, "part two")
    push_head(world.planner)
    newer = sha(world.planner)
    (world.at(wt) / "draft.txt").write_text("half done\n")

    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    waits = [p for p in world.pings.sent if p.startswith("c: waits for you: ")]
    assert len(waits) == 1 and waits[0].startswith(f"c: waits for you: the work left uncommitted in {wt} is behind {newer[:12]}")
    assert vcs(wt).status_porcelain().strip() == "?? draft.txt" and "c" not in d.run["tasks"]

    steps = f"`git add -A && git commit --no-verify -m '{so.WIP_SUBJECT}' && git rebase origin/c`"
    assert steps in waits[0]
    commit(wt, so.WIP_SUBJECT)
    mine = sha(wt)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert "c" not in d.run["tasks"]  # committed and not rebased yet
    # The rebase of that one commit.
    vcs(wt).switch_create("c", "refs/remotes/origin/c", force=True)
    vcs(wt).merge_squash(mine)
    commit(wt, so.WIP_SUBJECT)
    rebased = sha(wt)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["tasks"]["c"]["agent"] and sha(world.repo, "c") == rebased and sha(world.repo, "c~1") == newer
    assert shown(world.repo, "refs/heads/c", "draft.txt") == "half done"


def conflicted_pop(world, wt, detached=False):
    """Leaves `wt`, on a task's branch, as a `git stash pop` that conflicted does, or with `detached` as a rebase that did:
    `work.txt` unmerged. Returns the head."""
    at, work = vcs(wt), world.at(wt) / "work.txt"
    branch = at.symbolic_ref("HEAD")
    work.write_text("base\n")
    commit(wt, "base")
    base = sha(wt)
    at.switch_create("set-aside")
    work.write_text("theirs\n")
    commit(wt, "theirs")
    at.switch_create(branch, base, force=True)
    work.write_text("ours\n")
    commit(wt, "ours")
    head = sha(wt)
    if detached:
        repo = vcs(world.repo)
        repo.worktree_remove(wt)
        repo.worktree_add(wt, head)
    with pytest.raises(VcsError):
        vcs(wt).merge_squash("set-aside")
    return head


@pytest.mark.parametrize("detached", [False, True], ids=["a conflicted pop", "a conflicted rebase"])
def test_a_reused_worktree_with_unmerged_paths_waits_for_the_user_and_is_not_committed(world, detached):
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    wt = d.worktree("c")
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(wt, "refs/remotes/origin/main", branch="c")
    head = conflicted_pop(world, wt, detached)

    d.tick()
    waits = [p for p in world.pings.sent if p.startswith("c: waits for you: ")]
    assert len(waits) == 1 and waits[0].startswith(f"c: waits for you: the worktree at {wt} has unmerged paths: work.txt: ")
    assert "c" not in d.run["tasks"]
    assert sha(wt) == head and vcs(wt).status_porcelain().strip() == "UU work.txt"


@pytest.mark.parametrize("state", ["rebase-merge", "rebase-apply"])
def test_a_reused_worktree_with_a_resolved_rebase_not_yet_continued_waits_for_the_user_to_finish_it(world, state):
    world.plan(("c",))
    d = world.driver()
    wt = d.worktree("c")
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(wt, "refs/remotes/origin/main")  # detached, as a rebase leaves it until it ends
    (world.at(wt) / "work.txt").write_text("resolved\n")
    vcs(wt).make_dir(vcs(wt).git_path(state))

    d.tick()
    waits = [p for p in world.pings.sent if p.startswith("c: waits for you: ")]
    assert len(waits) == 1 and "rebase in progress" in waits[0] and "`git rebase --continue`" in waits[0]
    assert "worktree remove" not in waits[0] and "c" not in d.run["tasks"]
    assert (world.at(wt) / "work.txt").read_text() == "resolved\n"


def test_every_unmerged_status_code_of_git_counts_and_no_other():
    status = "".join(f"{code} {code}\n" for code in ["DD", "AU", "UD", "UA", "DU", "AA", "UU", " M", "M ", "A ", " D", "D ", "R ", "??"])
    assert so.Driver.unmerged(status) == ["DD", "AU", "UD", "UA", "DU", "AA", "UU"]


def test_a_drop_leaves_a_worktree_with_unmerged_paths_uncommitted(world):
    world.plan(("c",))
    seen = {}

    def conflicts(call):
        stops_for_re_planning(world, "c")(call)
        seen["head"] = conflicted_pop(world, call.cwd)
        return "stopped=needs re-planning"

    world.runner.behaviours["worker"] = [conflicts]
    d = world.driver()
    d.tick()
    world.clock.t += 1
    d.tick()
    wt = d.worktree("c")
    assert sha(world.repo, "c") == seen["head"] and vcs(wt).status_porcelain().strip() == "UU work.txt"
    assert f"worktree={wt} kept: it has unmerged paths, left uncommitted: work.txt" in d.run["tasks"]["c"]["report"]
    assert any(p.startswith("c: dropped: ") and f"its worktree {wt} is kept, with unmerged paths left uncommitted: work.txt; " in p
               for p in world.pings.sent)


@pytest.mark.parametrize("pr_state, line", [
    ("closed", "Its PR #1 was closed without merging: open a new one; the old one keeps the reviews it had."),
    ("open", "Its PR #1 is still open on the branch: push to it and report it as pr=, without opening another."),
    ("unread", "It had PR #1, whose state couldn't be read ("),
])
@under_a_directory_or_at_the_top
def test_a_resumed_attempt_is_told_what_main_changed_of_its_task_since_the_drop_and_what_became_of_its_pr(world, pr_state, line):
    world.plan(("c",))
    head = pushed_branch(world, "c", "earlier work")
    dropped_on = sha(world.planner)
    task = f"{world.data}/tasks/todo/c.md"
    world.on_main(lambda p: (p / task).write_text((p / task).read_text() + "\nA new criterion.\n"), "re-plan c")
    world.fake.pr_create("main", "c", "C", "")
    if pr_state == "closed":
        world.fake.close(1)
    if pr_state == "unread":
        world.fake.outage("pr_state", 2)  # both of sdd's attempts
    d = world.driver()
    old = {"final": {"state": "dropped", "reason": "checks failed"}, "report": ["failed=checks: main is broken", "note=slow"],
           "kept": {"pr": 1}, "dropped_on": {"main": dropped_on}}
    lines = d.resume_lines("c", head, "refs/sdd/attempts/c/1", old)
    assert "That attempt ended (dropped): checks failed" in lines and "failed=checks: main is broken" in lines and "note=slow" not in lines
    paths = " ".join(os.path.normpath(f"{world.data}/{x}") for x in ("tasks", "specs"))
    assert f"Changed on main since then: the task file (`git diff {dropped_on[:12]} origin/main -- {paths}` shows how)." in lines
    assert len([x for x in lines if x.startswith(line)]) == 1


def test_a_drop_puts_uncommitted_work_left_on_a_detached_head_on_the_tasks_branch(world):
    world.plan(("c",))

    def leaves_detached(call):
        move_on_main(world, "c", "todo", "in-progress")
        (world.at(call.cwd) / "draft.txt").write_text("half done\n")
        return "stopped=needs re-planning"

    world.runner.behaviours["worker"] = [leaves_detached]
    d = world.driver()
    d.tick()
    world.clock.t += 1
    d.tick()
    assert shown(world.repo, "refs/heads/c", "draft.txt") == "half done"
    assert not world.at(d.worktree("c")).exists() and d.run["tasks"]["c"]["kept"]["wip"]


@pytest.mark.parametrize("detached_at", ["the branch", "main"])
def test_a_drop_puts_work_left_on_a_detached_head_on_the_existing_branch_only_when_the_head_has_all_of_it(world, detached_at):
    world.plan(("c",))
    seen = {}

    def detaches(call):
        stops_for_re_planning(world, "c")(call)
        (world.at(call.cwd) / "done.txt").write_text("done\n")
        vcs(call.cwd).commit_all("part one", "done.txt")
        seen["part"] = sha(call.cwd)
        # `git checkout --detach`: the worktree made again, detached
        repo = vcs(world.repo)
        repo.worktree_remove(call.cwd)
        repo.worktree_add(call.cwd, seen["part"] if detached_at == "the branch" else "refs/remotes/origin/main")
        (world.at(call.cwd) / "draft.txt").write_text("half done\n")
        return "stopped=needs re-planning"

    world.runner.behaviours["worker"] = [detaches]
    d = world.driver()
    d.tick()
    world.clock.t += 1
    d.tick()
    if detached_at == "the branch":
        assert sha(world.repo, "refs/heads/c~1") == seen["part"] and not world.at(d.worktree("c")).exists()
        assert shown(world.repo, "refs/heads/c", "draft.txt") == "half done"
    else:  # moving the branch would drop part one from it
        assert sha(world.repo, "refs/heads/c") == seen["part"] and world.at(d.worktree("c")).exists()


@pytest.mark.parametrize("ends, pr_find", [("drop", "down"), ("stop", "up"), ("stop", "down")])
def test_a_branch_that_may_have_an_unreported_pr_gets_the_commits_of_a_stopped_attempt_and_nothing_of_a_dropped_one(world, ends, pr_find):
    world.plan(("c",))
    seen = {}

    def opens_pr_and_goes_on(call):
        world.open_pr(call)
        seen["pr_head"] = sha(call.cwd)
        (world.at(call.cwd) / "late.txt").write_text("late\n")
        commit(call.cwd, "late")
        seen["late"] = sha(call.cwd)
        (world.at(call.cwd) / "draft.txt").write_text("draft\n")
        return "stopped=needs re-planning" if ends == "drop" else "RUNNING"

    world.runner.behaviours["worker"] = [opens_pr_and_goes_on]
    d = world.driver(push_dropped="all")  # a WIP commit stays off a PR even so
    d.tick()
    if pr_find == "down":
        world.fake.outage("pr_find")
    if ends == "stop":
        d.store.update_control(lambda c: c.update(stop_now=True))
    world.clock.t += 1
    d.tick()
    assert d.run["tasks"]["c"]["final"]
    assert remote_ref(world, "refs/heads/c") == seen["late" if ends == "stop" else "pr_head"] != sha(world.repo, "refs/heads/c")
    if (ends, pr_find) == ("stop", "up"):
        assert d.run["tasks"]["c"]["pr"] == 1 and d.run["tasks"]["c"]["final"]["step"] == "review"


def test_a_look_whose_remote_cant_be_listed_fails_rather_than_finding_no_attempt(world):
    world.plan(("c",))
    d = world.driver()
    world.cut_remote()
    with pytest.raises(VcsError, match="ls-remote"):
        d.resume_point("c", act=False)


def test_a_directory_at_the_tasks_path_that_isnt_a_worktree_waits_for_the_user_until_it_is_gone(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(concurrency=2)
    wt = d.worktree("c")
    (world.at(wt) / "notes.txt").write_text("mine\n")
    d.tick()
    assert d.run["obstructed"]["c"].startswith(f"{wt} is in the way, and isn't a worktree of the repo")
    world.backend.rmtree(wt)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["tasks"]["c"]["agent"] and "c" not in d.run.get("skipped", {})


def test_a_pick_waits_for_the_user_when_a_worktree_with_nothing_to_resume_cant_be_removed(world, monkeypatch):
    world.plan(("c",))
    d = world.driver()
    wt = d.worktree("c")
    repo = vcs(world.repo)
    repo.fetch("origin")
    repo.worktree_add(wt, "refs/remotes/origin/main", branch="c")
    def locked(self, path, force=True):
        raise VcsError(f"git worktree remove failed:\nfatal: cannot remove a locked working tree;\nuse 'remove -f -f' to override or unlock first")

    monkeypatch.setattr(type(repo), "worktree_remove", locked)
    point, why = d.resume_point("c")
    assert point is None and why.startswith(f"the worktree at {wt} couldn't be removed: ")


def test_a_run_stopped_while_the_host_merges_a_pr_pushes_nothing_back_to_its_branch(world, monkeypatch):
    world.plan(("c",))
    world.host.wait = True
    d = world.driver()
    for _ in range(3):
        d.tick()
    assert world.requested() == [1]
    # The host merged the PR and deleted its branch, which the run hasn't seen yet.
    world.delete_remote_ref("refs/heads/c")
    monkeypatch.setattr(d, "check_merge", lambda slug, t: None)
    d.store.update_control(lambda c: c.update(stop_now=True))
    d.tick()
    assert d.run["tasks"]["c"]["final"]["reason"] == "left for the next run, at its merge step"
    assert not remote_ref(world, "refs/heads/c")


def test_a_drop_whose_look_at_main_fails_still_drops_the_task_and_says_so(world, monkeypatch):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    d.tick()

    def fails():
        raise so.Failure(["sdd", "root"], "no root")

    def step():
        raise so.Failure(["git", "push"], "rejected")

    monkeypatch.setattr(d, "data_rel", fails)
    d.run["tasks"]["a"]["attempts"]["triage:step"] = 1
    d.guard("a", step)  # its second failure drops the task, from guard's failure handler
    assert d.run["tasks"]["a"]["final"]["state"] == "dropped" and d.run["tasks"]["a"]["dropped_on"] is None
    assert world.pings.sent[-1] == "a: dropped: step failed again after triage: `git push` failed:"


def test_a_task_dropped_before_the_run_read_main_is_not_taken_again_for_prerequisites_it_always_had(world):
    world.plan(("b",), ("c", "--after", "b"))
    move_on_main(world, "b", "todo", "done/2026-01-01")
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    d.tick()
    d.list = {}  # as after a resume with the remote out of reach
    d.drop("c", "worker stopped: needs re-planning")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.refresh()
    assert d.pick() is None


def test_a_silent_agent_is_stopped_after_thirty_minutes_and_counts_as_a_failed_attempt(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = [lambda call: "RUNNING", world.open_pr]
    d = world.driver()
    d.tick()
    world.clock.t += 29 * 60
    d.tick()
    assert world.runner.stopped == []
    world.clock.t += 2 * 60
    d.tick()
    assert world.runner.stopped == [1001]
    assert d.run["tasks"]["a"]["attempts"] == {"worker": 1}
    world.drive(d)
    assert world.final(d) == {"a": "merged"}


def test_an_agent_waiting_on_a_command_it_started_is_stopped_only_at_the_longer_cap(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    world.runner.with_command = {1001}
    d = world.driver()
    d.tick()
    for at in (31 * 60, so.BUSY_STALL_SECONDS):
        world.clock.t = d.run["tasks"]["a"]["agent"]["last_change"] + at
        d.tick()
        assert world.runner.stopped == []
    world.clock.t += 1
    d.tick()
    assert world.runner.stopped == [1001]
    assert d.run["tasks"]["a"]["attempts"] == {"worker": 1}


def test_an_agent_whose_command_ended_has_thirty_minutes_from_then(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    world.runner.with_command = {1001}
    d = world.driver()
    d.tick()
    world.clock.t += 40 * 60
    d.tick()
    world.runner.with_command = set()
    world.clock.t += 29 * 60
    d.tick()
    assert world.runner.stopped == []
    world.clock.t += 2 * 60
    d.tick()
    assert world.runner.stopped == [1001]


def test_a_steps_second_agent_is_told_why_the_first_ended_and_what_it_left_in_the_worktree(world):
    world.plan(("a",))

    def stalls(call):
        world.claim_and_branch(call)
        (world.at(call.cwd) / "half.txt").write_text("half\n")
        commit(call.cwd, "half of a")
        for name in ("half.txt", "new/one.txt", "new/two.txt"):
            (world.at(call.cwd) / name).write_text("not committed\n")
        return "RUNNING"

    commits = []

    def offline(call):
        commits.append(vcs(call.cwd).log("HEAD", fmt="%h %s", limit=1)[0])
        return "unreachable=git push: could not resolve host"

    world.runner.behaviours.update(worker=[stalls, offline, world.push_pr], review=[lambda call: "Looks good.", world.review("0/0/1/0")],
                                   fix=[lambda call: "stopped=the checks fail", world.fix()])
    d = world.driver()
    d.tick()
    world.clock.t += 31 * 60
    world.drive(d)
    assert world.final(d) == {"a": "merged"}
    assert world.runner.roles() == ["worker"] * 3 + ["review"] * 2 + ["fix"] * 2 + ["rereview"]
    first, second, again, _, review, _, fix, rereview = world.runner.calls
    assert second.cwd == first.cwd and commits[0].endswith(" half of a")
    assert second.prompt.splitlines()[1:] == [
        "This is the 2nd attempt at this step: the first one stalled: no change in its worktree or output, and no command running, for 30 minutes. "
        f"The worktree holds its work, to continue from: uncommitted files: 3, commits since origin/main: {commits[0]}."]
    assert again.prompt == second.prompt  # run again once the remote is back, it is still the second attempt
    assert review.prompt.splitlines()[1:] == ["This is the 2nd attempt at this step: the first one ended without a usable report.", "probes=in-place"]
    assert "the first one stopped: the checks fail. The worktree holds its work, to continue from: uncommitted files: 0, commits since origin/main: " in fix.prompt
    assert "2nd attempt" not in rereview.prompt


def test_a_step_whose_second_agent_did_it_starts_its_next_one_as_a_first_attempt(world):
    world.plan(("a",))
    d = world.driver()
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d.tick()
    t = d.run["tasks"]["a"]
    t["agent"] = None
    prompts = []
    world.runner.behaviours["judge"] = lambda call: prompts.append(call.prompt) or [None, "decision=M1: drop: no", "decision=M1: drop: no"][len(prompts) - 1]
    for _ in range(3):
        d.dispatch("a", "judge", "You decide the disputed findings", t["worktree"])
        d.reap("a", t)
    assert ["2nd attempt" in p for p in prompts] == [False, True, False]


@pytest.mark.parametrize("leave, in_place", [
    (lambda wt: None, True),
    (lambda wt: (B.path(wt) / "notes.txt").write_text("not committed\n"), False),
    (lambda wt: commit_aside(wt, "not pushed"), False),
], ids=["the PR's head and nothing else", "uncommitted work", "an unpushed commit"])
def test_a_review_is_told_to_probe_in_place_only_in_a_worktree_that_holds_exactly_the_prs_head(world, leave, in_place):
    world.plan(("a",))

    def worker(call):
        report = world.open_pr(call)
        leave(call.cwd)
        return report

    world.runner.behaviours.update(worker=worker, review=lambda call: "RUNNING")
    d = world.driver()
    d.tick()
    d.tick()
    review = world.runner.calls[1]
    assert review.role == "review" and review.prompt.endswith("\nprobes=in-place") == in_place


def test_what_a_stopped_review_left_changed_in_the_worktree_is_restored_before_the_next_agent_starts(world):
    world.plan(("a",))
    found = []

    def stalls_on_a_probe(call):
        (world.at(call.cwd) / "a.txt").write_text("mutant\n")
        (world.at(call.cwd) / "probe.log").write_text("1 failed\n")
        return "RUNNING"

    def reviewer(call):
        found.append(vcs(call.cwd).status_porcelain().strip())
        return world.review()(call)

    world.runner.behaviours["review"] = [stalls_on_a_probe, reviewer]
    d = world.driver()
    d.tick()
    d.tick()
    world.clock.t += 31 * 60
    world.drive(d)
    assert world.runner.stopped == [1002]
    assert found == ["?? probe.log"]  # what a test run left isn't the driver's to delete
    assert "note=the round 1 review left 1 changed file(s) in the worktree: restored" in d.run["tasks"]["a"]["report"]
    assert world.final(d) == {"a": "merged"}


def test_a_review_that_left_the_worktree_on_another_commit_is_a_notice_and_nothing_there_is_reset(world):
    world.plan(("a",))

    def commits(call):
        commit_aside(call.cwd, "a reviewer's commit")
        (world.at(call.cwd) / "a.txt").write_text("not committed\n")
        return "Reviewed."

    world.runner.behaviours["review"] = [commits, lambda call: "RUNNING"]
    d = world.driver()
    for _ in range(3):
        d.tick()
    wt = os.path.join(d.wt_root, "a")
    assert (world.at(wt) / "a.txt").read_text() == "not committed\n"
    assert [n["text"] for n in d.run["notices"] if "another commit" in n["text"]] == [
        f"a: the round 1 review left {wt} on another commit than the one it reviewed ({sha(wt, 'HEAD~1')[:12]}), "
        "which a review never does: nothing was restored there"]


def test_a_restarted_driver_reads_the_report_of_an_agent_that_ended_meanwhile(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    d.tick()
    agent = d.run["tasks"]["a"]["agent"]
    world.ends(agent, world.open_pr(world.runner.calls[0]))
    world.runner.running.clear()

    again = world.make_driver()
    again.resume()
    world.drive(again)
    assert world.runner.roles() == ["worker", "review"]
    assert world.final(again) == {"a": "merged"}


def ask_q(p, blocks="a", q="q"):
    path = B.path(sdd("ask", q, "--title", "Per key?", "--task", "a", "--blocks", blocks, cwd=p).strip())
    text = path.read_text().replace("## Question\n", "## Question\n\nPer key?\n").replace("## Context\n", "## Context\n\nSee a.\n")
    path.write_text(text)


def answer_q(p, q="q", data="docs"):
    path = p / f"{data}/questions/open/{q}.md"
    path.write_text(path.read_text().replace("## Answer\n", "## Answer\n\nPer key.\n"))
    sdd("answer", q, cwd=p)


def asks_and_holds(world):
    def worker(call):
        world.on_main(ask_q, "ask q")  # on main before the branch forks, as if the hold's ship already ran
        return world.open_pr(call, held="q")
    return worker


def test_a_held_pr_frees_its_slot_and_a_fix_worker_takes_it_on_once_the_question_is_answered(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), world.open_pr], fix=world.fix())
    d = world.driver()
    for _ in range(4):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert d.run["tasks"]["a"]["held"] == "q"
    assert world.pings.sent[0] == "a: PR #1 is held on question q; answer it to let the run go on"
    assert world.runner.calls[1].role == "worker" and "Task c," in world.runner.calls[1].prompt

    world.on_main(answer_q, "answer q")
    world.drive(d)
    fix = next(c for c in world.runner.calls if c.role == "fix")
    assert "held question q is answered on main" in fix.prompt and "Task a," in fix.prompt
    assert world.final(d) == {"a": "merged", "c": "merged"}


@under_a_directory_or_at_the_top
def test_a_claim_pushed_since_the_last_refresh_is_seen(world):
    world.plan(("c",))
    d = world.driver()
    assert not d.claimed_elsewhere("c")
    move_on_main(world, "c", "todo", "in-progress")
    assert d.claimed_elsewhere("c")


@under_a_directory_or_at_the_top
def test_a_hold_ships_the_question_and_nothing_else_the_orchestrators_worktree_holds(world):
    d = holds_on_its_branch(world)
    (world.at(d.orch) / "stray.txt").write_text("left by an agent run there\n")
    d.tick()
    world.clock.t += 1
    d.tick()
    pull(world.planner)
    assert (world.planner / f"{world.data}/questions/open/q.md").is_file()
    assert not (world.planner / "stray.txt").exists()
    world.on_main(lambda p: answer_q(p, data=world.data), "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    tick_until_merged(world, d, "a")


def hands_back(world, role, extra, before=lambda call: None):
    """Behaviours whose worker, or fix worker of a round of findings, runs `before` in its worktree, so what it
    writes there rides in the PR, and ends its handback with `extra`; later fix workers just fix."""
    def agent(call):
        before(call)
        return world.open_pr(call) + extra if role == "worker" else world.fix(extra)(call)
    if role == "worker":
        return {"worker": [agent], "fix": world.fix()}
    return {"review": world.review("0/0/1/0", risk="medium"), "fix": [agent, world.fix()]}


@pytest.mark.parametrize("role", ["worker", "fix"])
def test_a_question_asked_on_the_pr_branch_that_blocks_the_task_holds_the_pr_until_answered_on_main(world, role):
    world.plan(("a",))
    world.runner.behaviours.update(hands_back(world, role, "\nheld=q", before=lambda call: ask_q(world.at(call.cwd))))
    first = world.drive(world.driver("first"))  # ends with the PR held
    assert first.run["tasks"]["a"]["held"] == "q"
    pull(world.planner)
    assert [q["slug"] for q in json.loads(sdd("questions", "--json", cwd=world.planner))] == ["q"]

    world.on_main(answer_q, "answer q")
    again = world.drive(world.driver("again", slugs=["a"]))  # takes the answered hold on at its start
    assert world.final(again) == {"a": "merged"}


def fail_fetches_after_the_next_merge(world, times):
    """The next PR the host merges is followed by `times` fetches that lose the ref to another one: for a test marked
    `fake_only`."""
    world.host.fail_fetches = times


def holds_on_its_branch(world):
    """A run going (c keeps it so) whose worker on a has its question only on the PR's branch, so the driver ships it to
    main to hold the PR."""
    world.plan(("a",), ("c",))

    def worker(call):
        if "Task c," in call.prompt:
            return "RUNNING"
        ask_q(world.at(call.cwd))
        return world.open_pr(call, held="q")

    world.runner.behaviours.update(worker=worker, fix=world.fix())
    return world.driver(concurrency=2)


def roles_on(world, slug):
    return [c.role for c in world.runner.calls if c.role == "triage" or f"Task {slug}," in c.prompt]


def answer_and_merge_the_same_pr(world, d):
    assert d.run["tasks"]["a"]["held"] == "q" and d.run["tasks"]["a"]["pr"] == 1
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    tick_until_merged(world, d, "a")
    assert roles_on(world, "a")[-2:] == ["fix", "review"] and roles_on(world, "a").count("worker") == 1
    assert "held question q is answered on main" in next(c for c in world.runner.calls if c.role == "fix").prompt


# One is tried again by `sdd ship`; two outlast its tries here, and the driver sees that the question is on main.
@pytest.mark.fake_only
@pytest.mark.parametrize("times", [1, 2])
def test_a_hold_that_merged_and_whose_next_fetch_fails_is_held_and_goes_on_with_the_same_pr_once_answered(world, times):
    d = holds_on_its_branch(world)
    fail_fetches_after_the_next_merge(world, times)
    d.tick()
    world.clock.t += 1
    d.tick()
    assert world.host.fail_fetches == 0 and not world.backend.world.lost_locks["fetch"]
    assert roles_on(world, "a") == ["worker"] and world.pings.sent == ["a: PR #1 is held on question q; answer it to let the run go on"]
    answer_and_merge_the_same_pr(world, d)


@pytest.mark.parametrize("verdict", ["drop=the hold landed, nothing is left to run again", "user=answer q", None])
def test_a_hold_that_lands_while_triage_looks_at_its_failure_is_held_whatever_triage_says(world, verdict):
    d = holds_on_its_branch(world)
    check_fails(world)

    def triage(call):
        lands(world, 2)
        return verdict

    world.runner.behaviours["triage"] = triage
    for _ in range(3):
        d.tick()
        world.clock.t += 1
    assert roles_on(world, "a") == ["worker", "triage"]
    answer_and_merge_the_same_pr(world, d)


def check_fails(world):
    """The hold's PR (#2) waits to merge, and its check fails."""
    world.host.wait = True
    world.fail(2, "ci")


def check_passes(world):
    world.host.wait = False
    world.passes(2)


def lands(world, number):
    check_passes(world)
    world.land(number)


def host_down_for_merges(world):
    world.fake.outage("pr_merge", 2)


@pytest.mark.parametrize("failure, verdict", [(check_fails, "retry=the check was flaky"), (check_fails, "drop=the check fails"), (host_down_for_merges, None)],
                         ids=["run again", "dropped and added back", "the host is out of reach"])
def test_a_hold_that_failed_before_it_landed_is_shipped_again_before_the_pr_goes_on(world, failure, verdict):
    d = holds_on_its_branch(world)
    failure(world)

    def triage(call):
        check_passes(world)
        return verdict

    world.runner.behaviours["triage"] = triage
    for _ in range(5):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
        if d.run["tasks"]["a"]["final"]:
            add(d, "a")
    assert "review" not in world.runner.roles()
    pull(world.planner)
    assert [q["slug"] for q in json.loads(sdd("questions", "--json", cwd=world.planner))] == ["q"]
    answer_and_merge_the_same_pr(world, d)


def test_a_hold_that_lands_and_is_answered_while_triage_looks_at_its_failure_goes_on_with_the_answer(world):
    d = holds_on_its_branch(world)
    check_fails(world)

    def triage(call):
        lands(world, 2)
        world.on_main(answer_q, "answer q")
        return "drop=the check fails"

    world.runner.behaviours["triage"] = triage
    tick_until_merged(world, d, "a")
    assert roles_on(world, "a") == ["worker", "triage", "fix", "review"] and len(world.host_calls("pr-create")) == 1
    assert next(c for c in world.runner.calls if c.role == "fix").prompt.count("held question q is answered on main") == 1


@pytest.mark.parametrize("run, how", [("two", "rework"), ("two", "add"), ("state", "add")], ids=["another run, rework", "another run, add", "the run started again"])
def test_a_dropped_pr_whose_hold_never_landed_is_held_by_whichever_run_here_takes_it_on(world, run, how):
    d = holds_on_its_branch(world)
    check_fails(world)
    world.runner.behaviours["triage"] = lambda call: "drop=the check fails"
    tick_until_dropped(world, d, "a")
    check_passes(world)
    world.plan(("e",))  # keeps the taker going while it holds a
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    taker = world.driver(run, slugs=["a", "e"], concurrency=2, let_go=so.let_go(d.run) if run == "state" else None)
    if how == "rework":
        send_back(world, "a", 1, 1)
    else:
        add(taker, "a")
    taker.tick()
    assert taker.run["tasks"]["a"]["held"] == "q" and roles_on(world, "a") == ["worker", "triage"]
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    tick_until_merged(world, taker, "a")
    assert "held question q is answered on main" in next(c for c in world.runner.calls if c.role == "fix").prompt


@pytest.mark.parametrize("role", ["worker", "fix"])
def test_a_question_that_blocks_only_a_later_task_rides_in_the_pr_and_holds_that_task_not_the_pr(world, role):
    world.plan(("a",), ("b", "--after", "a"))
    world.runner.behaviours.update(hands_back(world, role, "\nheld=q", before=lambda call: ask_q(world.at(call.cwd), blocks="b")))
    d = world.until_blocked(world.driver())
    assert world.final(d) == {"a": "merged"} and blocked_alerts(d) == [BLOCKED + "  b: question q"]
    assert "not_held=q: the agent reported a hold that names no open question blocking a" in d.run["tasks"]["a"]["report"]
    assert "## Questions raised during the run\n- q: Per key? (blocks b)" in so.report(d.status(), [])

    def ready(p):
        return [t["slug"] for t in json.loads(sdd("ready", "--json", cwd=p))["ready"]]
    pull(world.planner)
    assert ready(world.planner) == []
    world.on_main(answer_q, "answer q")
    assert ready(world.planner) == ["b"]


@pytest.mark.parametrize("role", ["worker", "fix"])
@pytest.mark.parametrize("held, line", [
    ("none", None),
    ("", None),
    ("conflicts with #7 in a.txt", "not_held=conflicts with #7 in a.txt: the agent reported a hold that names no open question blocking a"),
    ("nope", "not_held=nope: the agent reported a hold that names no open question blocking a"),
])
def test_a_hold_that_names_no_open_question_blocking_the_task_is_reported_and_the_pr_goes_on(world, role, held, line):
    world.plan(("a",))
    world.runner.behaviours.update(hands_back(world, role, f"\nheld={held}\nrejected=none\nfailed=none\nproposed="))
    d = world.drive(world.driver())
    assert world.final(d) == {"a": "merged"} and not any("held on" in p for p in world.pings.sent)
    assert [r for r in d.run["tasks"]["a"]["report"] if not r.startswith("final_fix=")] == ([line] if line else [])


def test_a_tasks_status_has_when_it_was_picked_up_its_agents_sessions_and_where_its_time_went(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/0/2", risk="low"), **{"final-fix": world.fix(path="a.txt", unfixed=0)})
    d = world.driver()
    world.drive(d, step=100)
    row = d.store.read("status.json")["done"][0]
    assert row["picked"] == 1_000_000.0
    assert [(a["role"], a["session"], a["resumed"]) for a in row["agents"]] == [(c.role, c.session, c.resume is not None) for c in world.runner.calls]
    assert row["agents"][2]["session"] == row["agents"][0]["session"]
    time = row["time"]
    assert time["agents"] == {"worker": 100, "review": 100, "final-fix": 100} and time["user"] == 0 and time["now"] is None
    assert time["total"] == row["at"] - row["picked"] and time["waiting"] == time["total"] - 300


def test_the_time_a_held_task_waited_on_its_answer_counts_as_on_the_user_and_its_agents_stay_with_it(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), world.open_pr], fix=world.fix())
    d = world.driver()
    for _ in range(4):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    held_since = d.run["tasks"]["a"]["held_since"]
    assert held_since is not None and d.store.read("status.json")["held"][0]["time"]["now"] == "user"

    world.clock.t += 3600
    world.on_main(answer_q, "answer q")
    world.drive(d)
    row = next(r for r in d.store.read("status.json")["done"] if r["slug"] == "a")
    assert row["picked"] == 1_000_000.0
    assert [a["role"] for a in row["agents"]] == [c.role for c in world.runner.calls if "Task a," in c.prompt]
    fix = next(a for a in row["agents"] if a["role"] == "fix")
    assert row["time"]["user"] == fix["started"] - held_since


def test_a_pr_left_to_the_user_that_the_same_run_takes_on_again_keeps_its_pickup_and_agents_and_counts_the_gap_as_on_the_user(world):
    world.plan(("a",))
    d = world.drive(world.driver(merge="none"))
    old = d.run["tasks"]["a"]
    world.clock.t += 600
    task = d.take_on_pr("a", 1, "sent back")
    assert (task["started"], task["agents"], task["user_seconds"]) == (old["started"], old["agents"], 600)


def test_of_two_runs_only_the_first_to_push_the_resume_lock_takes_an_answered_hold_on(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), lambda call: "RUNNING"], fix=world.fix())
    first = world.driver("one", concurrency=2)
    for _ in range(3):
        first.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert first.run["tasks"]["a"]["held"] == "q" and not first.run["finished"]  # c keeps it going

    world.on_main(answer_q, "answer q")
    second = world.driver("two", slugs=["a"])  # adopts the answered hold at its start
    assert (second.run["tasks"]["a"]["pr"], second.run["tasks"]["a"]["owner_ref"]) == (1, "refs/sdd/owner/a")
    world.clock.t += so.REFRESH_SECONDS + 1
    first.tick()
    assert first.run["tasks"]["a"]["final"]["state"] == "taken"
    assert world.runner.roles() == ["worker", "worker"]  # a's and c's: the first run started no fix worker on a

    world.drive(second)
    assert world.final(second) == {"a": "merged"}
    assert sdd_refs(world) == ""


def test_a_restarted_run_finds_the_lock_it_pushed_is_its_own(world):
    world.plan(("a",))
    d = world.driver()
    assert d.take_owner("a", "held on q") is True
    again = world.make_driver()
    assert again.take_owner("a", "your round 2 review") is True
    other = world.driver("other")
    assert other.take_owner("a", "your round 2 review") is False


def send_back(world, slug, pr, rnd):
    """What `sdd orchestrate rework` leaves: the user's review on the PR and the request for a run to take it on."""
    head = sha(world.remote, f"refs/heads/{slug}")
    world.comment(pr, f"<!-- sdd-review pr={pr} round={rnd} commit={head} findings=0/0/1/0 source=user -->\n\n1. Rename x\n")
    world.set_remote_ref(f"refs/sdd/rework/{slug}/{rnd}", head)


def sdd_refs(world, pattern="refs/sdd/*"):
    """The remote's refs under `pattern`, as `git ls-remote` lists them."""
    return "\n".join(f"{sha}\t{ref}" for ref, sha in vcs(world.remote).for_each_ref(pattern.rstrip("*")))


def test_a_sent_back_pr_waits_for_a_run_over_its_task_and_one_whose_target_waits_on_it_takes_it_on(world):
    world.plan(("a",), ("b",), ("t", "--after", "a"))
    world.runner.behaviours.update(review=world.review(risk="high"), fix=world.fix())
    world.drive(world.driver("first", merge="none", slugs=["a"]))
    send_back(world, "a", 1, 2)

    other = world.drive(world.driver("other", slugs=["b"]))  # --merge all, over b only
    assert world.final(other) == {"b": "merged"}
    assert "fix" not in world.runner.roles() and sdd_refs(world, "refs/sdd/rework/*") != ""

    target = world.drive(world.driver("target", targets=["t"]))  # sent back, a isn't a prerequisite outside the run
    assert world.final(target) == {"a": "merged", "t": "merged"}
    assert "round: 2" in next(c for c in world.runner.calls if c.role == "fix").prompt
    assert sdd_refs(world) == ""


def held_by_an_ended_run(world, run="first"):
    """Task a's PR #1, held on question q by run `first`, which ended."""
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=world.fix())
    first = world.drive_and_stop(world.driver(run))
    assert first.run["tasks"]["a"]["held"] == "q" and first.run["finished"]
    return first


def lock_from(world, slug, holder):
    """The lock of the task's PR as the run `holder` (`<host>:<run>`) pushes it."""
    repo = vcs(world.repo)
    lock = repo.commit_tree(repo.mktree(), f"{holder} takes {slug} on: PR #1 (0)")
    repo.push("origin", f"{lock}:refs/sdd/owner/{slug}")


def texts(d):
    return [n["text"] for n in d.run["notices"]]


@pytest.mark.parametrize("answered", ["before it starts", "while it runs"])
def test_a_run_over_every_task_takes_on_a_pr_an_ended_run_held_once_its_question_is_answered(world, answered):
    held_by_an_ended_run(world)
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # c keeps the run going
    if answered == "before it starts":
        world.on_main(answer_q, "answer q")
    d = world.driver("every", concurrency=2)
    d.tick()
    if answered == "while it runs":
        assert "a" not in d.run["tasks"]
        world.on_main(answer_q, "answer q")
        world.clock.t += so.REFRESH_SECONDS + 1
        d.tick()
    assert d.run["tasks"]["a"]["pr"] == 1 and "a: PR #1 was held on q, now answered: resuming it" in texts(d)
    fix = next(c for c in world.runner.calls if c.role == "fix")
    assert "held question q is answered on main" in fix.prompt and "Task a," in fix.prompt


def test_a_run_over_every_task_with_only_a_pr_an_ended_run_left_held_stays_and_takes_it_on_once_its_question_is_answered(world):
    held_by_an_ended_run(world)
    d = world.until_blocked(world.driver("every"))
    assert blocked_alerts(d) == [BLOCKED + "  a: it was left in progress by run first (PR #1), which ended: this run takes its PR on once question q is answered"]
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"a": "merged"} and d.run["finished"]["how"] == "done"


def test_a_task_an_ended_run_left_held_is_reported_as_left_by_it_and_as_this_runs_to_take_on(world):
    held_by_an_ended_run(world)
    d = world.drive(world.driver("target", targets=["a"]))
    assert "target a was left in progress by run first (PR #1), which ended: this run takes its PR on once question q is answered" in texts(d)


@pytest.mark.parametrize("answered", ["before the add", "after it"])
def test_a_task_added_while_its_pr_is_held_is_taken_on_once_its_question_is_answered(world, answered):
    held_by_an_ended_run(world)
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # c keeps the run going
    if answered == "before the add":
        world.on_main(answer_q, "answer q")
    d = world.driver("named", slugs=["c"], concurrency=2)
    d.tick()
    assert "a" not in d.run["tasks"]
    add(d, "a")
    d.tick()
    if answered == "after it":
        assert added_notices(d) == ["added a. Waiting: a on question q: its PR is taken on once it's answered"]
        assert "a" not in d.run["tasks"] and d.run["allowed"] == ["c", "a"]
        world.on_main(answer_q, "answer q")
        world.clock.t += so.REFRESH_SECONDS + 1
        d.tick()
    else:
        assert added_notices(d) == ["added a"]
    assert d.run["added"] == ["a"] and d.run["tasks"]["a"]["pr"] == 1 and world.runner.roles()[-1] == "fix"


def test_a_task_added_whose_lock_another_run_holds_is_not_added_and_the_notice_says_who_holds_it(world):
    held_by_an_ended_run(world)
    world.on_main(answer_q, "answer q")
    lock_from(world, "a", "elsewhere:far")
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver("named", slugs=["c"], concurrency=2)
    d.tick()
    add(d, "a")
    d.tick()
    assert added_notices(d) == ["not added: a: this run can't take its PR on: run far on elsewhere holds the lock of PR #1"]
    assert "a" not in d.run["tasks"] and d.run["allowed"] == ["c"]


@pytest.mark.parametrize("holder", ["a finished run here", "a run on another machine"])
def test_a_lock_a_finished_run_here_left_is_taken_over_and_one_another_machines_run_holds_is_not(world, holder):
    held_by_an_ended_run(world)
    world.on_main(answer_q, "answer q")
    host = so.socket.gethostname()
    world.store("far").write("run.json", {"finished": {"how": "done"}, "tasks": {}})  # a run here of that name ended
    lock_from(world, "a", f"{host}:first" if holder == "a finished run here" else "elsewhere:far")
    d = world.driver("every")
    if holder == "a finished run here":
        assert d.run["tasks"]["a"]["pr"] == 1
        assert subject(world.remote, "refs/sdd/owner/a").startswith(f"{host}:every takes a on: ")
    else:
        assert "a" not in d.run["tasks"]
        assert "a: this run can't take its PR on: run far on elsewhere holds the lock of PR #1" in texts(d)


def test_a_pr_whose_runs_driver_died_is_taken_on_by_a_run_that_covers_it_and_the_dead_run_resumed_gives_it_up(world):
    world.plan(("a",))
    world.runner.behaviours["review"] = lambda call: "RUNNING"
    one = world.driver("one", slugs=["a"])
    for _ in range(2):
        one.tick()
    assert world.runner.roles() == ["worker", "review"] and one.run["tasks"]["a"]["owner_ref"]
    one.run["pid"] = one.run["tasks"]["a"]["agent"]["pid"] = None  # its driver and its agent died
    one.save()

    world.runner.behaviours["review"] = world.review()
    two = world.driver("two")
    assert two.run["tasks"]["a"]["pr"] == 1 and "a: PR #1 was left in progress by run one, whose driver isn't running: resuming it" in texts(two)
    again = world.make_driver("one")
    again.resume()
    again.tick()
    assert again.run["tasks"]["a"]["final"]["state"] == "taken"
    assert f"a: run two on {so.socket.gethostname()} took PR #1 on while this run's driver wasn't running" in texts(again)
    assert subject(world.remote, "refs/sdd/owner/a").startswith(f"{so.socket.gethostname()}:two ")
    assert world.at(two.run["tasks"]["a"]["worktree"]).is_dir()


@pytest.mark.parametrize("left", ["clean at the PR's head", "behind the PR's head", "with work in it"])
def test_the_worktree_an_ended_run_left_is_reused_at_the_prs_head_replaced_behind_it_and_left_to_the_user_with_work_in_it(world, left):
    first = held_by_an_ended_run(world)
    wt = world.at(first.run["tasks"]["a"]["worktree"])
    (world.repo / vcs(world.repo).git_path("info/exclude")).append_text("kept.txt\n")
    (wt / "kept.txt").write_text("ignored, so the worktree is clean\n")
    if left == "behind the PR's head":
        planner = world.planner.vcs
        planner.fetch("origin")
        planner.switch_create("a", "refs/remotes/origin/a", force=True)
        (world.planner / "more.txt").write_text("more\n")
        commit(world.planner, "more")
        push_head(world.planner)
        planner.switch_create("main", "refs/remotes/origin/main", force=True)
    if left == "with work in it":
        (wt / "notes.txt").write_text("not pushed\n")
    world.on_main(answer_q, "answer q")
    d = world.driver("every")
    if left == "with work in it":
        assert "a" not in d.run["tasks"] and sdd_refs(world) == ""
        assert world.pings.sent[-1] == (f"a: this run can't take its PR on: the worktree {wt} has work that isn't pushed: save what you need "
                                        f"from it, then `git worktree remove --force {wt}` lets the run take it on")
        return
    assert d.run["tasks"]["a"]["worktree"] == str(wt)
    assert sha(wt) == sha(world.remote, "refs/heads/a")
    assert (wt / "kept.txt").exists() == (left == "clean at the PR's head")


@pytest.mark.parametrize("alongside", ["another task in flight", "nothing else"])
def test_a_task_added_whose_worktree_has_work_in_it_waits_and_is_taken_on_once_the_worktree_is_removed(world, alongside):
    first = held_by_an_ended_run(world)
    wt = world.at(first.run["tasks"]["a"]["worktree"])
    (wt / "notes.txt").write_text("not pushed\n")
    world.on_main(answer_q, "answer q")
    holds = (f"the worktree {wt} has work that isn't pushed: save what you need from it, then `git worktree remove --force {wt}` "
             "lets the run take it on")
    if alongside == "nothing else":
        d = world.driver("every")
        add(d, "a")
        left = "a: it was left in progress by run first (PR #1), which ended: "
        world.drive(d)
        assert blocked_alerts(d) == [BLOCKED + f"  {left}this run can't take its PR on: {holds}"]
        world.drive_and_stop(d)
        assert f"\n- {left}this run couldn't take its PR on: {holds}; once that's cleared, `sdd orchestrate start --detach --run every` takes its PR on\n" in report_of(d)
        return
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver("named", slugs=["c"], concurrency=2)
    d.tick()
    add(d, "a")
    d.tick()
    assert added_notices(d) == [f"added a. Waiting: a on its worktree: {holds}"]
    assert "a" not in d.run["tasks"]
    vcs(world.repo).worktree_remove(str(wt))
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["tasks"]["a"]["pr"] == 1 and world.runner.roles()[-1] == "fix"


def test_an_ended_runs_hold_on_a_question_that_blocks_only_another_task_now_is_taken_on_once_that_question_is_answered(world):
    held_by_an_ended_run(world)
    world.plan(("b", "--after", "a"))

    def blocks_b(p):
        path = p / "docs/questions/open/q.md"
        path.write_text(path.read_text().replace("blocks: [a]", "blocks: [b]"))
    world.on_main(blocks_b, "q blocks b")
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # c keeps the run going
    d = world.driver("every", concurrency=2)
    d.tick()
    assert "a" not in d.run["tasks"]
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["tasks"]["a"]["pr"] == 1 and "a: PR #1 was held on q, now answered: resuming it" in texts(d)
    assert "held question q is answered on main" in next(c for c in world.runner.calls if c.role == "fix").prompt


def tick_until_merged(world, d, slug, state="merged"):
    """Ticks without a timed refresh coming due until `slug` merges, so the pass that merged it is the last one."""
    for _ in range(10):
        d.tick()
        if (d.run["tasks"][slug]["final"] or {}).get("state") == state:
            return
        world.clock.t += 1
    raise AssertionError(f"{slug} wasn't {state}; agents so far: {world.runner.roles()}")


def tick_until_dropped(world, d, slug):
    tick_until_merged(world, d, slug, "dropped")


def test_a_run_at_its_concurrency_takes_on_an_ended_runs_answered_hold_once_a_slot_frees_before_a_new_pick(world):
    held_by_an_ended_run(world)
    world.plan(("c",), ("d",))
    world.runner.behaviours["worker"] = world.runs_on
    d = world.driver("every")
    d.tick()
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert "a" not in d.run["tasks"] and d.run["tasks"]["c"]["agent"]
    finish_running_worker(world, d, "c", next(c for c in world.runner.calls if "Task c," in c.prompt))
    tick_until_merged(world, d, "c")
    assert d.run["tasks"]["a"]["pr"] == 1 and "a: PR #1 was held on q, now answered: resuming it" in texts(d)
    assert d.run["tasks"]["a"]["agent"]["role"] == "fix" and "d" not in d.run["tasks"]
    assert "held question q is answered on main" in world.runner.calls[-1].prompt


def test_a_run_at_its_concurrency_takes_its_own_answered_hold_on_in_the_slot_a_merge_frees_before_a_new_pick(world):
    world.plan(("a",), ("c",), ("d",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), world.runs_on, world.runs_on], fix=world.fix())
    d = world.driver()
    for _ in range(2):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert d.run["tasks"]["a"]["held"] == "q" and d.run["tasks"]["c"]["agent"]
    world.on_main(answer_q, "answer q")
    d.tick()  # a timed refresh sees the answer, with the slot c holds full
    assert d.run["tasks"]["a"]["held"] == "q"
    finish_running_worker(world, d, "c", next(c for c in world.runner.calls if "Task c," in c.prompt))
    tick_until_merged(world, d, "c")
    assert d.run["tasks"]["a"]["held"] is None and d.run["tasks"]["a"]["agent"]["role"] == "fix" and "d" not in d.run["tasks"]
    assert "held question q is answered on main" in world.runner.calls[-1].prompt and "Task a," in world.runner.calls[-1].prompt


def test_a_stopping_run_leaves_its_answered_hold_held_with_a_slot_free(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), world.runs_on], fix=world.fix())
    d = world.driver(concurrency=2)
    for _ in range(2):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert d.run["tasks"]["a"]["held"] == "q" and d.run["tasks"]["c"]["agent"]
    d.store.update_control(lambda c: c.update(stop=True))
    world.on_main(answer_q, "answer q")
    d.tick()  # a refresh sees the answer with a slot free, c still at work
    finish_running_worker(world, d, "c", next(c for c in world.runner.calls if "Task c," in c.prompt))
    world.drive(d)
    assert d.run["finished"]["how"] == "stopped"
    assert d.run["tasks"]["a"]["held"] == "q" and not d.run["tasks"]["a"]["final"]
    assert "fix" not in world.runner.roles() and sdd_refs(world, "refs/sdd/owner/a") == ""


def test_a_refresh_with_a_slot_free_resumes_the_runs_own_answered_hold_ahead_of_a_pr_an_ended_run_left_held(world):
    held_by_an_ended_run(world)
    world.plan(("c",), ("e",))

    def holds_on_r(call):
        world.on_main(lambda p: ask_q(p, blocks="c", q="r"), "ask r")
        return world.open_pr(call, held="r")
    world.runner.behaviours.update(worker=[holds_on_r, world.runs_on], fix=world.fix())
    d = world.driver("every")
    for _ in range(2):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert d.run["tasks"]["c"]["held"] == "r" and d.run["tasks"]["e"]["agent"] and "a" not in d.run["tasks"]
    finish_running_worker(world, d, "e", next(c for c in world.runner.calls if "Task e," in c.prompt))
    tick_until_merged(world, d, "e")  # frees e's slot, with nothing left to pick
    world.on_main(answer_q, "answer q")
    world.on_main(lambda p: answer_q(p, "r"), "answer r")
    d.tick()  # the refresh the merge asks for finds both answered, and one slot free
    assert d.run["tasks"]["c"]["held"] is None and d.run["tasks"]["c"]["agent"]
    assert "c: question r is answered; a fix worker takes the PR on" in texts(d)
    assert "a" not in d.run["tasks"] and d.slot_waits == {"a"}


def test_a_pr_waiting_for_a_slot_whose_take_on_the_host_cut_off_still_waits_and_keeps_the_run_going(world):
    held_by_an_ended_run(world)
    world.plan(("c",))
    world.runner.behaviours["worker"] = world.runs_on
    d = world.driver("every")
    d.tick()
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.slot_waits == {"a"} and d.run["tasks"]["c"]["agent"]

    agent = d.run["tasks"]["c"]["agent"]  # c's worker stops for re-planning: its slot frees, and nothing merged
    world.ends(agent, "stopped=needs re-planning: it overlaps a")
    world.fake.outage("pr_find", 4)  # both of sdd's attempts, here and at the refresh that follows
    world.clock.t += 1
    d.tick()
    assert "a" not in d.run["tasks"] and d.slot_waits == {"a"} and not d.run.get("finished")
    world.drive(d)
    assert world.final(d) == {"a": "merged", "c": "dropped"}


def test_a_task_a_run_took_over_is_left_by_that_run_though_the_run_it_took_it_from_saved_its_state_after(world):
    world.plan(("a",))
    world.runner.behaviours["review"] = lambda call: "RUNNING"
    one = world.driver("one", slugs=["a"])
    for _ in range(2):
        one.tick()
    one.run["pid"] = one.run["tasks"]["a"]["agent"]["pid"] = None
    one.save()
    two = world.driver("two")
    assert two.run["tasks"]["a"]["pr"] == 1
    two.run["pid"] = None  # two's driver stops too, with the PR in progress
    two.save()
    again = world.make_driver("one")
    again.resume()
    again.tick()
    assert again.run["tasks"]["a"]["final"]["state"] == "taken"
    one = world.store("one")
    one.write("run.json", one.read("run.json"))  # saved after two
    assert so.left_by_ended_run(world.runs().states(), "a", "three")[0] == "two"


def test_the_run_having_a_task_is_the_one_with_the_newest_record_of_it_a_pr_a_restart_waits_to_take_on_included(backend):
    runs = backend.runs(os.path.join(backend.root, "runs"))

    def run(name, going, tasks=None, **state):
        runs.store(name).write("run.json", {"pid": os.getpid() if going else None, "finished": None if going else 1, "tasks": tasks or {}, **state})

    run("held-it", True, {"a": {"final": None, "held": "q1", "started": 10}})
    run("took-it-over", False, {"a": {"final": None, "held": "q2", "started": 15, "taken_at": 20}})
    assert so.run_having(runs.states(), "a")[0] == "took-it-over"  # though held-it is going
    run("started-again", True, left={"a": {"final": None, "held": "q3", "started": 15, "taken_at": 30}}, take_on=["a"])
    found = so.run_having(runs.states(), "a")
    assert (found[0], found[2]["held"], found[3]) == ("started-again", "q3", True)
    assert so.run_having(runs.states(), "a", but="started-again")[0] == "took-it-over"


def test_a_pr_a_run_took_over_and_left_to_the_user_before_it_was_started_again_isnt_left_by_the_run_it_took_it_from(backend):
    runs = backend.runs(os.path.join(backend.root, "runs"))
    for name, state in {"held-it": {"tasks": {"a": {"final": None, "held": "q", "started": 10}}},
                        "took-it-over": {"tasks": {}, "earlier": {"a": {"final": {"state": "user"}, "started": 15, "taken_at": 20}}}}.items():
        runs.store(name).write("run.json", {"pid": None, "finished": 1, **state})
    assert so.left_by_ended_run(runs.states(), "a", "every") is None


@pytest.mark.parametrize("meanwhile", ["none", "left it to the user", "holds it on a later question", "was started again and waits to take it on"])
def test_a_run_whose_held_pr_another_run_took_over_meanwhile_gives_it_up_once_its_question_is_answered(world, meanwhile):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), lambda call: "RUNNING"], fix=lambda call: "RUNNING")
    d = world.driver("first", concurrency=2)
    for _ in range(3):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert d.run["tasks"]["a"]["held"] == "q"
    took = {"started": world.clock.t, "taken_at": world.clock.t}  # after first held the PR, which never learns of it
    state = {"none": None,
             "left it to the user": {"tasks": {"a": {**took, "final": {"state": "user"}}}},
             "holds it on a later question": {"tasks": {"a": {**took, "final": None, "held": "q2"}}},
             "was started again and waits to take it on": {"tasks": {}, "left": {"a": {**took, "final": None, "held": "q2"}}, "take_on": ["a"]}}[meanwhile]
    if state:
        world.store("meanwhile").write("run.json", {"pid": None, "finished": 1, **state})
    world.clock.t += 1
    world.on_main(answer_q, "answer q")
    d.tick()
    if not state:
        assert d.run["tasks"]["a"]["held"] is None and d.run["tasks"]["a"]["agent"]["role"] == "fix"
        return
    final = d.run["tasks"]["a"]["final"]
    assert (final["state"], final["reason"]) == ("taken", "question q is answered, but run meanwhile took PR #1 over while it was held")
    assert (so.run_having(world.runs().states(), "a") or [None])[0] == (None if meanwhile == "left it to the user" else "meanwhile")


def test_an_answered_hold_and_a_rework_of_one_pr_go_to_one_run(world):
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=world.fix())
    world.drive(world.driver("first"))  # ends with the PR held
    world.on_main(answer_q, "answer q")
    send_back(world, "a", 1, 1)

    landing = world.driver("landing", merge="none", slugs=["a"])  # takes the answered hold on at its start
    other = world.driver("other", slugs=["a"])
    other.tick()
    assert other.run["tasks"] == {}
    world.drive(landing)
    assert world.runner.roles().count("fix") == 1 and world.final(landing) == {"a": "user"}
    assert sdd_refs(world) == ""


def test_a_run_holds_the_lock_of_a_pr_it_works_on_except_while_the_pr_is_held(world):
    world.plan(("a",), ("c",))
    other = world.driver("other", slugs=["a"])
    seen = []

    def watched(reviewer):
        def review(call):
            seen.append((sdd_refs(world, "refs/sdd/owner/*") != "", other.take_owner("a", "x")))
            return reviewer(call)
        return review

    def fix_holding(call):
        world.on_main(ask_q, "ask q")
        return world.fix(extra="\nheld=q")(call)

    world.runner.behaviours.update(worker=lambda call: world.open_pr(call) if "Task a," in call.prompt else "RUNNING",  # c keeps the run going
                                   review=watched(world.review("0/0/1/0", risk="medium")), rereview=watched(world.review()),
                                   fix=[fix_holding, world.fix()])
    d = world.driver(concurrency=2)

    def tick_until(done):
        for _ in range(10):
            d.tick()
            world.clock.t += so.REFRESH_SECONDS + 1
            if done(d.run["tasks"]["a"]):
                return
        raise AssertionError(f"agents so far: {world.runner.roles()}")

    tick_until(lambda t: t["held"])
    assert sdd_refs(world) == ""
    world.on_main(answer_q, "answer q")
    tick_until(lambda t: t["final"])
    assert seen == [(True, False), (True, False)]
    assert world.final(d)["a"] == "merged" and sdd_refs(world) == ""


def test_a_lock_left_on_a_task_makes_the_run_that_opens_its_pr_wait_for_the_user_instead_of_dropping_it(world):
    world.plan(("a",))
    world.driver("gone", slugs=["a"]).take_owner("a", "PR #0")
    d = world.driver()
    for _ in range(3):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert world.final(d) == {"a": None} and world.runner.roles() == ["worker"]
    assert world.pings.sent == [f"a: {so.socket.gethostname()}:gone holds the lock of PR #1, so this run waits; "
                                "if that run is gone, `git push origin :refs/sdd/owner/a` frees it"]

    world.delete_remote_ref("refs/sdd/owner/a")
    world.drive(d)
    assert world.final(d) == {"a": "merged"} and world.runner.roles() == ["worker", "review"]
    assert sdd_refs(world) == ""


def test_a_lock_whose_delete_the_remote_refused_is_deleted_at_the_next_refresh(world, monkeypatch):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=lambda call: world.open_pr(call) if "Task a," in call.prompt else "RUNNING",  # c keeps the run going
                                   review=world.review(risk="high"))
    Vcs = type(vcs(world.repo))
    real, answers = Vcs.push, ["fatal: unable to access the remote"]

    def push_answering(vcs, remote, refspec, lease=None, retry=True):
        if refspec == ":refs/sdd/owner/a" and answers:
            raise VcsError("git push failed", answers.pop(0), ["git", "push", remote, refspec])
        return real(vcs, remote, refspec, lease=lease, retry=retry)

    monkeypatch.setattr(Vcs, "push", push_answering)
    d = world.driver(merge="none", concurrency=2)
    for _ in range(3):
        d.tick()
    assert world.final(d)["a"] == "user" and not answers
    assert sdd_refs(world, "refs/sdd/owner/*") != "" and d.run["tasks"]["a"]["owner_ref"]

    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert sdd_refs(world, "refs/sdd/owner/*") == "" and not d.run["tasks"]["a"]["owner_ref"]

    # A lock the user freed by hand meanwhile, on a remote that refuses to delete a missing ref (this git doesn't).
    d.run["tasks"]["a"]["owner_ref"] = "refs/sdd/owner/a"
    answers.append("error: unable to delete 'refs/sdd/owner/a': remote ref does not exist")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert not answers and not d.run["tasks"]["a"]["owner_ref"]


def test_a_target_removed_on_main_covers_nothing_and_the_run_goes_on(world):
    world.plan(("a",), ("b",), ("t", "--after", "b"))
    world.runner.behaviours.update(review=world.review(risk="high"))
    world.drive(world.driver("first", merge="none", slugs=["a"]))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(targets=["t"], concurrency=2)  # a free slot, so the request reaches the scope check
    d.tick()
    world.on_main(lambda p: (p / "docs/tasks/todo/t.md").unlink(), "remove t")
    send_back(world, "a", 1, 2)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["targets"]["t"]["paused"] and "a" not in d.run["tasks"]
    assert sdd_refs(world, "refs/sdd/rework/*") != ""


def test_a_second_run_leaves_alone_the_tasks_another_run_claimed_but_not_those_sharing_their_spec(world):
    world.on_main(lambda p: sdd("spec", "store", "--title", "Store", cwd=p))
    world.plan(("a", "--spec", "store"), ("b", "--spec", "store"))

    def claims(call):
        slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
        world.on_main(lambda p: (p / f"docs/tasks/todo/{slug}.md").rename(p / f"docs/tasks/in-progress/{slug}.md"), f"claim {slug}")
        return "RUNNING"

    world.runner.behaviours["worker"] = claims
    first = world.driver("one")
    first.tick()
    second = world.driver("two", concurrency=3)
    second.tick()
    assert set(first.run["tasks"]) == {"a"} and set(second.run["tasks"]) == {"b"}
    assert first.orch != second.orch


def test_a_task_whose_claim_was_pushed_since_the_last_refresh_is_skipped_before_a_worker_starts(world):
    world.plan(("a",), ("b",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(concurrency=2)
    d.refresh()
    world.planner.vcs.push("origin", "HEAD:refs/heads/claim/a")
    d.fill_slots()
    assert set(d.run["tasks"]) == {"b"} and d.run["skipped"] == {"a": "claimed by another run or session"}
    assert world.runner.roles() == ["worker"]


def test_a_worker_whose_claim_another_run_won_ends_its_task_as_taken_not_failed(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "taken=a is in-progress, not todo/tech-debt/bug (already claimed?)"
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker"]
    assert d.run["tasks"]["a"]["final"]["state"] == "taken"


def test_the_status_graph_has_every_task_of_the_run_and_an_edge_from_each_prerequisite_to_its_dependent(world):
    world.plan(("a",), ("b", "--after", "a"), ("c", "--after", "b"), ("d",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    d.tick()
    graph = d.status()["graph"]
    assert {n["slug"]: (n["kind"], n["state"]) for n in graph["nodes"]} == {
        "a": ("flight", "worker"), "b": ("queue", "prerequisite a"), "c": ("queue", "prerequisite b"), "d": ("queue", "next free slot")}
    assert sorted(graph["edges"]) == [["a", "b"], ["b", "c"]]


def test_targets_follow_the_graph_and_pause_when_the_plan_grows_past_the_limit(world):
    world.plan(("a",), ("t", "--after", "a"), ("other",))
    world.runner.behaviours["worker"] = [lambda call: "RUNNING"]
    d = world.driver(targets=["t"], replan_limit=1)
    d.tick()

    def grow(p):
        for slug in ("x", "y"):
            sdd("new", slug, "--title", slug, cwd=p)
        sdd("dep", "add", "t", "x", "y", cwd=p)

    world.on_main(grow)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    info = d.run["targets"]["t"]
    assert info["paused"] and info["seen"] == [["x", "y"], []]
    assert world.pings.sent == ["target t grew by 2 tasks since the start: paused until `sdd orchestrate continue --run state t`"]
    assert list(d.candidates()) == []

    d.store.update_control(lambda c: c.update({"continue": ["t"]}))
    d.tick()
    assert not d.run["targets"]["t"]["paused"]
    assert {slug for slug, _, _ in d.candidates()} == {"x", "y"}
    queue = {q["slug"]: q["waits"] for q in d.status()["queue"]}
    assert queue == {"x": "next free slot", "y": "next free slot", "t": "prerequisite a; prerequisite x; prerequisite y"}


def test_a_small_change_to_a_targets_plan_is_a_notice_and_the_run_goes_on(world):
    world.plan(("a",), ("t", "--after", "a"))
    world.runner.behaviours["worker"] = [lambda call: "RUNNING"]
    d = world.driver(targets=["t"])
    d.tick()
    world.on_main(lambda p: (sdd("new", "x", "--title", "x", cwd=p), sdd("dep", "add", "t", "x", cwd=p)))
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert not d.run["targets"]["t"]["paused"] and world.pings.sent == []
    assert d.run["notices"][-1]["text"] == "target t's plan changed since the start: added x; removed none"


def test_a_target_another_run_has_is_left_to_it_while_that_run_goes_and_is_this_runs_to_take_on_while_its_driver_is_down(world):
    world.plan(("t",), ("u",))
    world.on_main(lambda p: (p / "docs/tasks/todo/t.md").rename(p / "docs/tasks/in-progress/t.md"), "claim t")
    other = world.store("other")
    other.write("run.json", {"pid": None, "finished": None, "tasks": {"t": {"pr": 7, "final": None}}})
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # keeps the run going
    d = world.driver(targets=["t", "u"])
    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert not d.run["targets"]["t"]["paused"] and set(d.run["tasks"]) == {"u"}
    assert world.pings.sent == ["target t was left in progress by run other (PR #7), whose driver isn't running: this run can't take its PR on: it has no open PR"]

    other.write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {"t": {"pr": 7, "final": None}}})
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["notices"][-1]["text"] == "target t belongs to run other (PR #7), which is going: this run leaves it to that one"
    assert len(world.pings.sent) == 1


def claim_on_main(world, slug, run=None):
    """Claims the task on main as `sdd start` does, by the run `run` (`<host>:<run>`) if given."""
    def claim(p):
        path = (p / f"docs/tasks/todo/{slug}.md").rename(p / f"docs/tasks/in-progress/{slug}.md")
        stamp = "2026-12-09T10:00:00+01:00 dev@example.com a1b2c3" + (f" run={run}" if run else "")
        path.write_text(path.read_text().replace("---\n", f"---\nclaimed: {stamp}\n", 1))
    world.on_main(claim, f"claim {slug}")


def report_of(d):
    return d.store.read_text("report.md")


BLOCKED = ("blocked: none of its tasks can start or move; the run waits for what holds them and says so again after 30 min "
           "with nothing moving:\n")


def blocked_alerts(d):
    return [n["text"] for n in d.run["notices"] if n["blocking"] and n["text"].startswith(("blocked: ", "still blocked, "))]


def test_named_tasks_behind_a_prerequisite_an_earlier_run_holds_block_the_run_with_an_alert_listing_each_with_what_holds_it(world):
    world.plan(("a",), ("x",), ("b", "--after", "x"), ("c", "--after", "b"))
    claim_on_main(world, "x")
    world.store("earlier").write("run.json", {"pid": None, "finished": None, "tasks": {"x": {"pr": 7, "final": None}}})
    d = world.until_blocked(world.driver(slugs=["a", "b", "c"], outside_ok=True))
    assert world.final(d) == {"a": "merged"} and not d.run["finished"]
    held = "prerequisite x belongs to run earlier (PR #7), whose driver isn't running: `sdd orchestrate start --detach --run earlier` resumes it"
    alert = BLOCKED + f"  b: {held}\n  c: waits on b, which never started either"
    code, lines = so.watch(d.store, 0, is_alive=lambda pid: True)
    assert code == so.WAIT_NEEDS_YOU and lines[:2] == ["run state needs you:", f"- {alert}"]
    assert world.pings.sent == [alert]


@pytest.mark.parametrize("setup, who", [
    (lambda world: (world.plan(("t",)), claim_on_main(world, "t")),
     "is in-progress outside any run on this machine, claimed 2026-12-09T10:00:00+01:00 dev@example.com a1b2c3: "
     "this run leaves it to whoever has it"),
    # The run the claim or the lock names, said only as far as this machine knows it: neither text says it ended.
    (lambda world: (world.plan(("t",)), claim_on_main(world, "t", run=f"{so.socket.gethostname()}:all-4")),
     "is in-progress, claimed by run all-4, which has no state on this machine: this run leaves it to whoever has it"),
    (lambda world: (world.plan(("t",)), claim_on_main(world, "t", run="laptop:all-2")),
     "is in-progress, claimed by run all-2 on laptop, which this machine can't check: this run leaves it to whoever has it"),
    (lambda world: (world.plan(("t",)), claim_on_main(world, "t", run=f"{so.socket.gethostname()}:all-4"), lock_from(world, "t", "laptop:all-2")),
     "is in-progress, claimed by run all-2 on laptop, which this machine can't check: this run leaves it to whoever has it"),
    # Left to the user by a run that then ended: what the run did with it outlives the run.
    (lambda world: (world.plan(("t",)), claim_on_main(world, "t", run=f"{so.socket.gethostname()}:all-4"),
                    world.store("all-4").write("run.json", {"pid": None, "finished": {"how": "done"}, "tasks": {
                        "t": {"pr": 5, "final": {"state": "user"}}}})),
     "is in-progress, claimed by run all-4 (ended, after it left it to you): this run leaves it to whoever has it"),
])
def test_a_named_task_someone_else_has_in_progress_blocks_the_run_which_says_who_has_it(world, setup, who):
    setup(world)
    d = world.drive(world.driver(slugs=["t"]))
    assert world.runner.roles() == [] and blocked_alerts(d) == [BLOCKED + f"  t: it {who}"]


@pytest.mark.parametrize("settings", [{"slugs": ["t"]}, {"targets": ["t"]}], ids=["named", "target"])
def test_a_run_whose_only_task_someone_else_has_ends_once_they_finish_it(world, settings):
    world.plan(("t",))
    claim_on_main(world, "t")
    d = world.until_blocked(world.driver(**settings))
    world.finish_on_main("t")
    world.clock.t += so.REFRESH_SECONDS + 1
    assert d.tick() and d.run["finished"]["how"] == "done" and world.runner.roles() == []


def test_a_task_lost_to_a_claim_that_lands_later_is_held_by_it_and_is_the_runs_to_take_once_released(world):
    world.plan(("t",))
    world.runner.behaviours["worker"] = [lambda call: "taken=another session is claiming it", world.open_pr]
    d = world.until_blocked(world.driver(slugs=["t"]))
    assert blocked_alerts(d) == [BLOCKED + "  t: claimed by another run or session: another session is claiming it"]
    claim_on_main(world, "t")
    world.clock.t += so.REFRESH_SECONDS + 1
    assert not d.tick()
    move_on_main(world, "t", "in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"t": "merged"}


@pytest.mark.parametrize("lost", ["before the pick", "by its worker"])
def test_a_task_someone_else_claimed_is_the_runs_to_take_once_they_release_it(world, lost):
    world.plan(("t",))

    def loses_the_claim(call):
        claim_on_main(world, "t")
        return "taken=another session claimed it first"
    if lost == "by its worker":
        world.runner.behaviours["worker"] = [loses_the_claim, world.open_pr]
    else:
        claim_on_main(world, "t")
    d = world.until_blocked(world.driver(slugs=["t"]))
    assert blocked_alerts(d) == [BLOCKED + "  t: it is in-progress outside any run on this machine, claimed 2026-12-09T10:00:00+01:00 "
                                 "dev@example.com a1b2c3: this run leaves it to whoever has it"]
    move_on_main(world, "t", "in-progress", "todo")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"t": "merged"} and d.run["finished"]["how"] == "done"


def test_claims_names_each_tasks_run_and_whether_anyone_works_on_it(world, monkeypatch, capsys):
    here = so.socket.gethostname()
    slugs = ("live", "left", "lent", "held", "asks", "back", "done", "dead", "stuck", "quit", "gone", "far", "solo", "a")  # a stays todo
    world.plan(*[(s,) for s in slugs])
    for slug, run in (("live", "going"), ("left", "going"), ("lent", "gone"), ("held", "ended"), ("asks", "going"), ("back", "going"),
                      ("done", "ended"), ("dead", "dead"), ("stuck", "dead"), ("quit", "dead"), ("gone", "gone")):
        claim_on_main(world, slug, run=f"{here}:{run}")
    claim_on_main(world, "far", run="laptop:all-2")
    claim_on_main(world, "solo")
    world.on_main(lambda p: ask_q(p, blocks="held"))
    world.on_main(lambda p: ask_q(p, q="r"))  # `going` holds asks on it, though it blocks only a
    world.on_main(lambda p: ask_q(p, blocks="stuck", q="s"))  # blocks stuck, which its run doesn't hold on it
    lock_from(world, "lent", f"{here}:going")  # taken on by `going` from a run that claimed it and is gone: the lock wins
    world.host.found.update(live=[1], held=[2], gone=[3], done=[4])
    base = "repo/.git/sdd-orchestrate"
    world.store(f"{base}/going").write("run.json", {"pid": os.getpid(), "finished": None, "left": {"back": {"final": None}}, "take_on": ["back"],
                                                     "tasks": {"live": {"final": None}, "lent": {"final": None}, "left": {"final": {"state": "user"}},
                                                               "asks": {"final": None, "held": "r"}}})
    world.store(f"{base}/ended").write("run.json", {"pid": None, "finished": {"how": "done"}, "tasks": {
        "held": {"final": None, "held": "q"}, "done": {"final": {"state": "user"}}}})
    world.store(f"{base}/dead").write("run.json", {"pid": None, "finished": None, "tasks": {"dead": {"final": None}, "stuck": {"final": None},
                                                                                         "quit": {"final": {"state": "user"}}}})

    def claims(*args):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "claims", *args])
        cli.main()
        return capsys.readouterr()

    rows = {r["slug"]: r for r in json.loads(claims("--json").out)}
    assert {s: (r["run"], r["host"], r["verdict"], r["why"], r["pr"], r["question"]) for s, r in rows.items()} == {
        "live": ("going", here, "running", "running", 1, None),
        "lent": ("going", here, "running", "running", None, None),
        "left": ("going", here, "orphaned", "going, but left it to you", None, None),
        "asks": ("going", here, "orphaned", "going, but holds it on question r", None, "r"),
        "back": ("going", here, "orphaned", "going, and takes its PR on once nothing holds it", None, None),
        "held": ("ended", here, "orphaned", "ended", 2, "q"),
        "done": ("ended", here, "orphaned", "ended, after it left it to you", 4, None),
        "dead": ("dead", here, "orphaned", "driver not running", None, None),
        "stuck": ("dead", here, "orphaned", "driver not running", None, "s"),
        "quit": ("dead", here, "orphaned", "driver not running, after it left it to you", None, None),
        "gone": ("gone", here, "orphaned", "no state on this machine", 3, None),
        "far": ("all-2", "laptop", "unknown", "can't check from here", None, None),
        "solo": (None, None, "outside a run", "claimed outside a run", None, None),
    }
    printed = claims()
    assert printed.out.splitlines() == [
        "asks   run going: going, but holds it on question r → orphaned (no PR), waits for an answer to question r",
        "back   run going: going, and takes its PR on once nothing holds it → orphaned (no PR)",
        "dead   run dead: driver not running → orphaned (no PR)",
        "done   run ended: ended, after it left it to you → orphaned (PR #4)",
        "far    run all-2 on laptop: can't check from here",
        "gone   run gone: no state on this machine → orphaned (PR #3)",
        "held   run ended: ended → orphaned (PR #2), waits for an answer to question q",
        "left   run going: going, but left it to you → orphaned (no PR)",
        "lent   run going: running (no PR)",
        "live   run going: running (PR #1)",
        "quit   run dead: driver not running, after it left it to you → orphaned (no PR)",
        "solo   claimed outside a run",
        "stuck  run dead: driver not running → orphaned (no PR), waits for an answer to question s",
    ]
    release = "`sdd release {0}` puts it back for a run to take: it has no PR to go on with"
    back = ('`sdd orchestrate rework {0} -m "<finding>"` sends PR #{1} back with what to fix, or `sdd orchestrate add {0}` takes it on as it '
            "stands, in a run that is going")
    resume = "run dead still has it: `sdd orchestrate start --detach --run dead` resumes it"
    hints = {
        "back": release.format("back"),  # its run takes on only a PR
        "dead": resume,
        "done": "yours to merge, or " + back.format("done", 4),
        "gone": "if that run is gone, " + back.format("gone", 3),
        "held": "`sdd orchestrate start --detach held` takes PR #2 on once question q is answered, and so does `sdd orchestrate add held` "
                "in a run that is going",
        "left": release.format("left"),
        "quit": release.format("quit"),
        "stuck": resume,
    }
    assert printed.err.splitlines() == [f"{s}: {hint}" for s, hint in hints.items()]
    assert {s: r["next"] for s, r in rows.items() if r["next"]} == hints
    assert [r["slug"] for r in json.loads(claims("--orphaned", "--json").out)] == ["asks", "back", "dead", "done", "gone", "held", "left", "quit", "stuck"]


def claims_next(world, monkeypatch, capsys):
    """What `sdd orchestrate claims` names to take each task on, by slug."""
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "claims", "--json"])
    cli.main()
    return {r["slug"]: r["next"] for r in json.loads(capsys.readouterr().out)}


@pytest.mark.parametrize("ended", [False, True], ids=["run going", "run ended"])
def test_claims_names_for_a_dropped_task_with_no_pr_the_add_that_shows_what_taking_it_back_overrides(world, monkeypatch, capsys, ended):
    d = dropped_claimed(world, plan=(("c",), ("x",)))
    if ended:
        d.store.update_control(lambda c: c.update(stop=True))
        assert d.tick()
    hint = claims_next(world, monkeypatch, capsys)["c"]
    assert hint == ("`sdd orchestrate add c` in a run that is going, or `sdd orchestrate start --detach c` for a new one, prints what taking it "
                    "back would override and changes nothing; its `--force` takes it back, once the user agrees to that")
    with pytest.raises(SystemExit, match="it takes --force to take back what a run dropped"):
        if ended:
            start_detached(world, monkeypatch, "c", "--run", "other")
        else:
            monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "add", "c", "--run", d.name])
            cli.main()


@pytest.mark.parametrize("state", ["at work before its PR", "held on a question since answered"])
def test_claims_names_no_release_of_a_task_a_going_run_goes_on_with_by_itself(world, monkeypatch, capsys, state):
    world.plan(("a",))
    claim_on_main(world, "a", run=f"{so.socket.gethostname()}:first")
    base = "repo/.git/sdd-orchestrate"
    world.store(f"{base}/first").write("run.json", {"pid": None, "finished": {"how": "stopped"}, "tasks": {"a": {"started": 1, "final": {"state": "stopped"}}}})
    held = "q" if state.startswith("held") else None
    world.store(f"{base}/second").write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {"a": {"started": 2, "final": None, "held": held}}})
    assert claims_next(world, monkeypatch, capsys) == {"a": None}


@pytest.mark.parametrize("state", ["dropped", "merged"])
def test_claims_goes_by_the_newest_record_of_a_task_not_by_the_run_its_claim_names(world, monkeypatch, capsys, state):
    world.plan(("a",))
    claim_on_main(world, "a", run=f"{so.socket.gethostname()}:first")
    base = "repo/.git/sdd-orchestrate"
    world.store(f"{base}/first").write("run.json", {"pid": None, "finished": {"how": "done"}, "tasks": {"a": {"started": 1, "final": None, "held": "q"}}})
    world.store(f"{base}/second").write("run.json", {"pid": None, "finished": {"how": "done"}, "tasks": {"a": {"started": 2, "final": {"state": state}}}})
    hint = claims_next(world, monkeypatch, capsys)["a"]
    assert hint.startswith("`sdd orchestrate add a`" if state == "dropped" else "`sdd done a` finishes it")


def test_claims_names_the_lock_to_free_first_for_a_pr_locked_by_a_run_with_no_state_here(world, monkeypatch, capsys):
    """`add` can't take the PR on while that run, which may be another clone's, has its lock."""
    world.plan(("a",), ("c",))
    claim_on_main(world, "a")
    pushed_branch(world, "a", "work")
    world.host.found.update(a=[1])
    lock_from(world, "a", f"{so.socket.gethostname()}:gone")
    assert claims_next(world, monkeypatch, capsys)["a"].startswith(
        "if that run is gone, `git push origin :refs/sdd/owner/a` frees its lock, then `sdd orchestrate rework a ")
    d = world.driver("other", slugs=["c"], concurrency=2)
    world.runner.behaviours["worker"] = world.runs_on
    assert d.adopt_one("a")[0] == "not"
    world.delete_remote_ref("refs/sdd/owner/a")
    assert d.adopt_one("a") == ("taken", 1)


def test_a_runs_agents_get_the_run_in_their_environment(world, monkeypatch):
    """The agents' processes get it from the runner's environment: test_cli.py's
    `test_a_claude_runner_gives_its_agents_the_run_in_their_environment`."""
    started = {}

    class Started(Exception):
        pass

    def driver(repo, store, runner, notifier):
        started["runner"] = runner
        raise Started

    monkeypatch.setattr(cli.PORTS, "driver", driver)
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--run", "all-4", "--agent-command", "agent"])
    with pytest.raises(Started):
        cli.main()
    assert started["runner"].env["SDD_RUN"] == f"{so.socket.gethostname()}:all-4"


@pytest.mark.parametrize("preset, expected", [(None, str(so.BG_WAIT_CEILING_MS)), ("0", "0")], ids=["default", "override"])
def test_agents_get_the_background_wait_ceiling_unless_already_set(monkeypatch, tmp_path, preset, expected):
    if preset is None:
        monkeypatch.delenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", preset)
    seen = tmp_path / "seen"
    agent = f"{sys.executable} -c 'import os, sys; open(sys.argv[1], \"w\").write(os.environ.get(\"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS\", \"\"))' {seen}"
    runner = so.ClaudeRunner(agent)
    pid = runner.start("prompt", str(tmp_path), str(tmp_path / "log"), session="s")
    assert runner.procs[pid].wait(timeout=30) == 0
    assert seen.read_text() == expected


@pytest.mark.parametrize("resume", [False, True])
def test_a_running_agent_is_found_by_its_session(tmp_path, resume):
    runner = so.ClaudeRunner(f"{sys.executable} -c 'import time; time.sleep(60)'")
    session = str(uuid.uuid4())
    given = {"resume": session} if resume else {"session": session}
    pid = runner.start("a prompt\nof two lines", str(tmp_path), str(tmp_path / "log"), **given)
    try:
        assert runner.find(session) == pid
    finally:
        runner.stop(pid)
        runner.procs[pid].wait(timeout=30)
    assert runner.find(session) is None


def holds_on_q(world):
    return hands_back(world, "worker", "\nheld=q", before=lambda call: ask_q(world.at(call.cwd)))


@pytest.mark.parametrize("prerequisite, behaviours, settings, reason, behind", [
    ("a", holds_on_q, {}, "its PR #1 is held on question q", "prerequisite a is held on question q"),
    ("a", lambda world: {"review": world.review(risk="high")}, {"merge": "medium"},
     "its PR #1 is left to you: approved; risk high is above merge=medium", "prerequisite a is left to you in this run"),
    ("a", lambda world: {"worker": lambda call: "Done! The PR is up."}, {},
     "it was dropped: the worker agent ended without a usable report, twice; `sdd orchestrate add a --run state` has this run take it again",
     "prerequisite a was dropped in this run"),
    (("a", "--needs", "secret"), lambda world: {}, {}, "needs secret", "prerequisite a is skipped: it needs secret"),
], ids=["held", "left to the user", "dropped", "needs"])
def test_a_task_the_run_held_left_to_the_user_dropped_or_skipped_blocks_it_with_an_alert_saying_so_for_it_and_the_one_behind(
        world, prerequisite, behaviours, settings, reason, behind):
    world.plan(prerequisite if isinstance(prerequisite, tuple) else (prerequisite,), ("b", "--after", "a"))
    world.runner.behaviours.update(behaviours(world))
    d = world.until_blocked(world.driver(**settings))
    assert blocked_alerts(d) == [BLOCKED + f"  a: {reason}\n  b: {behind}"]


def test_a_run_whose_pr_is_held_goes_on_with_it_once_the_question_is_answered_and_then_ends(world):
    world.plan(("a",))
    world.runner.behaviours.update(worker=asks_and_holds(world), fix=world.fix())
    d = world.until_blocked(world.driver())
    world.on_main(answer_q, "answer q")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"a": "merged"} and d.run["finished"]["how"] == "done"


@pytest.mark.parametrize("user", ["merges it", "releases the task"])
def test_a_run_whose_only_pr_is_left_to_the_user_stays_until_they_merge_it_or_takes_the_task_again_once_released(world, user):
    world.plan(("a",))
    d = world.until_blocked(world.driver(merge="none"))
    if user == "merges it":
        world.land(1)
        world.clock.t += so.REFRESH_SECONDS + 1
        assert d.tick() and d.run["finished"]["how"] == "done" and world.final(d) == {"a": "merged"}
        return
    move_on_main(world, "a", "in-progress", "todo")
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    world.clock.t += so.REFRESH_SECONDS + 1
    assert not d.tick()
    assert d.run["blocked"] is None and d.run["tasks"]["a"]["agent"]["role"] == "worker"


def left_to_user_twice(world, *more):
    """A run with two PRs left to the user for their review, blocked on them: a's PR #1 and b's PR #2. `more`: tasks
    planned with them, as `world.plan` takes them."""
    world.plan(("a", "--user-review", "check the layout"), ("b", "--user-review", "try the deploy"), *more)
    return world.until_blocked(world.driver())


def done_rows(d):
    return {r["slug"]: f"{r['state']}: {r['reason']}" for r in d.status()["done"]}


def test_a_pr_left_to_the_user_that_main_has_done_reads_as_merged_by_them_with_no_host_call_and_leaves_their_review(world, capsys):
    d = left_to_user_twice(world)
    world.land(1)
    # Past the check interval, so a refresh that asked the host before reading main would ask it of PR #1.
    world.clock.t = d.run["tasks"]["a"]["final"]["at"] + so.USER_PR_CHECK_SECONDS + 1
    d.tick()
    assert ["pr-state", "1"] not in world.host_calls("pr-state")
    assert world.final(d) == {"a": "merged", "b": "user"}
    assert done_rows(d) == {"a": "merged: by you (PR #1)", "b": "user: approved; you review this task: try the deploy"}
    assert d.vcs.rev_parse("refs/heads/a", check=False) is None and d.vcs.rev_parse("refs/heads/b", check=False)
    d.write_status()
    cli.print_status(d.store, False)
    assert "  a\tmerged: by you (PR #1)\n" in capsys.readouterr().out
    stop(world, d)
    report = d.store.read_text("report.md")
    assert "| a | #1 | low | merged: by you (PR #1) |" in report
    assert "## Left for your review\n- b: try the deploy\n" in report


def test_a_pr_left_to_the_user_that_they_closed_reads_as_closed_by_them_once_the_host_is_next_asked(world):
    d = left_to_user_twice(world, ("c", "--after", "a"))
    world.fake.close(1)
    world.tick_until(d, d.run["tasks"]["a"]["final"]["at"] + so.USER_PR_CHECK_SECONDS - 1)
    assert world.final(d) == {"a": "user", "b": "user"}
    world.tick_until(d, world.clock.t + so.REFRESH_SECONDS + 1)
    assert world.final(d) == {"a": "closed", "b": "user"}
    assert done_rows(d)["a"] == "closed: by you (PR #1)"
    asked = world.host_calls("pr-state").count(["pr-state", "1"])
    world.tick_until(d, world.clock.t + so.USER_PR_CHECK_SECONDS + so.REFRESH_SECONDS + 1)
    assert world.host_calls("pr-state").count(["pr-state", "1"]) == asked  # closed: only main says what follows
    holds = d.blocked_on()
    assert (holds["a"], holds["c"]) == (["its PR #1 was closed: by you (PR #1)"], ["prerequisite a had its PR closed by you in this run"])
    stop(world, d)
    assert "## Left for your review\n- b: try the deploy\n" in d.store.read_text("report.md")


def test_a_pr_the_user_closed_and_then_merged_reads_as_merged_by_them_once_main_has_it_done(world):
    d = left_to_user_twice(world)
    world.fake.close(1)
    world.tick_until(d, d.run["tasks"]["a"]["final"]["at"] + so.USER_PR_CHECK_SECONDS + so.REFRESH_SECONDS + 1)
    assert world.final(d) == {"a": "closed", "b": "user"}
    world.land(1)  # reopened and merged
    world.tick_until(d, world.clock.t + so.REFRESH_SECONDS + 1)
    assert world.final(d) == {"a": "merged", "b": "user"}
    assert d.run["tasks"]["a"]["final"]["left"] == "approved; you review this task: check the layout"
    assert done_rows(d)["a"] == "merged: by you (PR #1)"


def test_a_pr_the_host_says_the_user_merged_reads_as_merged_by_them_at_the_next_check_though_main_doesnt_have_it_done(world):
    d = left_to_user_twice(world)
    world.fake.prs[1]["state"] = "merged"  # merged without its task moving to done: task data kept elsewhere
    world.tick_until(d, d.run["tasks"]["a"]["final"]["at"] + so.USER_PR_CHECK_SECONDS - 1)
    assert world.final(d) == {"a": "user", "b": "user"}
    world.tick_until(d, world.clock.t + so.REFRESH_SECONDS + 1)
    assert world.final(d) == {"a": "merged", "b": "user"}
    assert done_rows(d)["a"] == "merged: by you (PR #1)"
    assert d.vcs.rev_parse("refs/heads/a", check=False) is None and d.vcs.rev_parse("refs/heads/b", check=False)


def test_a_pr_still_open_stays_left_to_the_user_and_the_host_is_asked_of_it_once_every_check_interval(world):
    d = left_to_user_twice(world)
    # A check comes at the first pass once the interval is over, so each may come a pass late.
    world.tick_until(d, d.run["tasks"]["a"]["final"]["at"] + 3 * (so.USER_PR_CHECK_SECONDS + so.REFRESH_SECONDS + 1))
    assert world.host_calls("pr-state").count(["pr-state", "1"]) == 3
    assert world.final(d) == {"a": "user", "b": "user"}


def page_rule(selector):
    """The declarations of the progress page's CSS rule whose selector list has `selector`."""
    for selectors, body in re.findall(r"([^{}]+)\{([^}]*)\}", cli.UI_PAGE.split("<style>")[1].split("</style>")[0]):
        if selector in [s.strip() for s in selectors.split(",")]:
            return body.strip()
    raise AssertionError(f"no rule for {selector}")


@pytest.mark.parametrize("state, colour, legend", [("merged", "--ok", "merged"), ("user", "--warn", "left to you"),
                                                   ("closed", "--muted", "closed by you"), ("dropped", "--bad", "ended otherwise")])
def test_the_progress_page_colours_each_outcome_in_the_done_table_and_the_graph(state, colour, legend):
    # The Done table's cell and the graph's node take their class from the final state; a merge by the user is `merged`.
    assert page_rule(f".{state}") == f"color: var({colour});"
    node = "ended" if state == "dropped" else state
    assert f"stroke: var({colour});" in page_rule(f".node.{node} rect")
    assert re.search(rf'<i style="border-color: var\({colour}\)[^"]*"></i>{legend}<', cli.UI_PAGE)


def test_a_task_whose_pr_the_run_took_on_from_an_ended_run_and_left_to_the_user_is_taken_again_once_released(world):
    held_by_an_ended_run(world)
    world.on_main(answer_q, "answer q")
    d = world.until_blocked(world.driver("every", merge="none"))
    assert world.final(d) == {"a": "user"}
    move_on_main(world, "a", "in-progress", "todo")
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    world.clock.t += so.REFRESH_SECONDS + 1
    assert not d.tick()
    assert d.run["blocked"] is None and d.run["tasks"]["a"]["agent"]["role"] == "worker"


def test_a_run_that_spent_its_budget_stays_blocked_and_once_stopped_reports_the_tasks_it_never_started(world):
    world.plan(("a",), ("b",), ("c", "--after", "b"), ("d", "--after", "c"))
    d = world.until_blocked(world.driver(budget={"tasks": 1}))
    spent = "the run's budget was spent before it started"
    never = [f"a: {spent}", f"c: {spent}", "d: waits on c, which never started either"]
    assert world.final(d) == {"b": "merged"} and blocked_alerts(d) == [BLOCKED + "\n".join(f"  {n}" for n in never)]
    world.drive_and_stop(d)
    assert "## Never started\n" + "".join(f"- {n}\n" for n in never) in report_of(d)
    assert world.pings.sent == [*blocked_alerts(d), "run stopped: 1 merged, 0 held, 3 never started"]


def test_a_resumed_driver_out_of_reach_holds_a_pr_on_a_question_only_main_has(world):
    world.plan(("a",))
    world.runner.behaviours.update(worker=world.runs_on)
    d = world.driver()
    d.tick()
    world.on_main(ask_q, "ask q")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()  # the last time the run reads main
    worker = d.run["tasks"]["a"]["agent"]
    world.ends(worker, world.push_pr(world.runner.calls[0]) + "\nheld=q")

    again = world.make_driver()
    world.cut_remote()
    again.resume()
    again.tick()
    assert again.run["tasks"]["a"]["held"] == "q"


def test_a_resumed_run_stopped_before_it_could_read_main_doesnt_report_its_tasks_as_gone_from_it(world):
    world.plan(("p",), ("b", "--after", "p"))
    world.until_blocked(world.driver(slugs=["b"], outside_ok=True))
    again = world.make_driver()
    world.cut_remote()
    again.resume()
    again.store.update_control(lambda c: c.update(stop=True))
    assert again.tick() and again.run["finished"]["how"] == "stopped"
    assert "isn't a task on main" not in report_of(again)


def test_a_named_task_the_budget_kept_from_starting_is_listed_for_the_budget_not_for_its_needs(world):
    world.plan(("a",), ("n", "--after", "a", "--needs", "user"))
    d = world.until_blocked(world.driver(slugs=["a", "n"], budget={"tasks": 1}))
    assert world.final(d) == {"a": "merged"} and blocked_alerts(d) == [BLOCKED + "  n: the run's budget was spent before it started"]


def test_a_run_over_every_task_blocked_on_an_open_question_lists_that_task_and_one_skipped_for_its_needs(world):
    world.plan(("a",), ("c",), ("s", "--needs", "secret"))
    world.on_main(ask_q, "ask q")
    d = world.until_blocked(world.driver())
    assert world.final(d) == {"c": "merged"} and blocked_alerts(d) == [BLOCKED + "  a: question q\n  s: needs secret"]


def test_a_run_over_every_task_whose_only_one_left_is_skipped_for_its_needs_stays_until_it_is_added_and_done(world):
    world.plan(("c",), ("s", "--needs", "secret"))
    d = world.until_blocked(world.driver())
    assert world.final(d) == {"c": "merged"} and blocked_alerts(d) == [BLOCKED + "  s: needs secret"]
    add(d, "s")
    world.drive(d)
    assert world.final(d) == {"c": "merged", "s": "merged"} and d.run["finished"]["how"] == "done"


def test_a_listed_task_removed_on_main_doesnt_keep_the_run_and_the_report_lists_it(world):
    world.plan(("a",), ("b", "--after", "a"))
    d = world.driver()
    world.on_main(lambda p: (p / "docs/tasks/todo/b.md").unlink(), "remove b")
    world.drive(d)
    assert world.final(d) == {"a": "merged"} and d.run["finished"]["how"] == "done"
    assert "## Never started\n- b: it isn't a task on main any more\n" in report_of(d)


def failing_worktree_adds(monkeypatch):
    """`git worktree add` fails, as a post-checkout hook that exits 1 makes it, until the function returned is called."""
    Vcs = type(vcs(B.root))
    real, broken = Vcs.worktree_add, [True]

    def worktree_add(self, path, rev=None, branch=None):
        if broken:
            raise VcsError("git worktree add failed", "fatal: run_command returned non-zero status for hooks/post-checkout")
        return real(self, path, rev, branch)

    monkeypatch.setattr(Vcs, "worktree_add", worktree_add)
    return broken.clear


def test_a_retake_that_fails_is_told_once_tried_again_on_each_refresh_and_archives_the_attempt_once(world, monkeypatch):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    repo, earlier = vcs(world.repo), str(world.tmp / "earlier")
    repo.worktree_add(earlier, "refs/heads/main", branch="a")
    commit_aside(earlier, "earlier work")
    repo.worktree_remove(earlier)
    fixed = failing_worktree_adds(monkeypatch)
    for _ in range(3):
        assert not d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert len([p for p in world.pings.sent if p.startswith("a: skipped, its earlier attempt couldn't be resumed: ")]) == 1
    assert [ref for ref, _ in repo.for_each_ref("refs/sdd/attempts/a")] == ["refs/sdd/attempts/a/1"]
    fixed()
    d.tick()
    assert "It resumes an earlier attempt" in world.runner.calls[0].prompt


def test_a_run_whose_only_task_waits_on_one_outside_it_stays_and_alerts_once_then_again_after_30_minutes_with_nothing_moving(world):
    world.plan(("p",), ("b", "--after", "p"))
    d = world.driver(slugs=["b"], outside_ok=True)
    start = world.clock.t
    world.tick_until(d, start + so.BLOCKED_ALERT_SECONDS - 60)
    alert = BLOCKED + "  b: prerequisite p isn't in this run"
    assert world.runner.roles() == [] and not d.run["finished"] and blocked_alerts(d) == [alert]
    code, lines = so.watch(d.store, 0)
    assert code == so.WAIT_NEEDS_YOU and lines[:2] == ["run state needs you:", f"- {alert}"]
    # Relaying the first alert isn't anything moving: the second comes 30 minutes after it, and not before the next 30.
    world.tick_until(d, start + 2 * so.BLOCKED_ALERT_SECONDS - 60)
    assert blocked_alerts(d) == [alert, "still blocked, nothing moved for 30 min:\n  b: prerequisite p isn't in this run"]
    assert not d.run["finished"]


def test_a_run_whose_target_is_paused_on_a_re_plan_stays_blocked_until_the_user_continues_it(world):
    world.plan(("t",))
    d = world.driver(targets=["t"], replan_limit=0)
    world.on_main(lambda p: (sdd("new", "n", "--title", "N", cwd=p), sdd("dep", "add", "t", "n", cwd=p)))
    world.until_blocked(d)
    assert blocked_alerts(d) == [BLOCKED + "  t: the target grew by 1 tasks since the start: paused until `sdd orchestrate continue --run state t`"]
    d.store.update_control(lambda c: c.update({"continue": ["t"]}))
    world.drive(d)
    assert world.final(d) == {"n": "merged", "t": "merged"}


def test_a_run_whose_target_was_removed_on_main_stays_blocked_until_targets_drops_it(world):
    world.plan(("a",), ("t",))
    d = world.driver(targets=["a", "t"])
    world.on_main(lambda p: (p / "docs/tasks/todo/t.md").unlink(), "remove t")
    world.until_blocked(d)
    assert blocked_alerts(d) == [BLOCKED + "  t: the target isn't a task on main any more (removed or renamed): `sdd orchestrate targets` sets the run's targets"]
    d.store.update_control(lambda c: c.update(targets=["a"]))
    world.drive(d)
    assert world.final(d) == {"a": "merged"} and d.run["finished"]["how"] == "done"


def test_a_blocked_run_takes_a_task_once_its_prerequisite_is_done_on_main_counts_30_minutes_afresh_and_ends_once_all_are_done(world):
    world.plan(("p",), ("q",), ("b", "--after", "p"), ("c", "--after", "q"))
    d = world.driver(slugs=["b", "c"], outside_ok=True)
    start = world.clock.t
    world.tick_until(d, start + 20 * 60)
    world.finish_on_main("p")
    assert not d.tick() and d.run["blocked"] is None  # b starts
    blocked = world.until_blocked(d).run["blocked"]["since"]
    assert world.final(d) == {"b": "merged"}
    world.tick_until(d, blocked + so.BLOCKED_ALERT_SECONDS - 60)
    c = "  c: prerequisite q isn't in this run"
    alerts = [BLOCKED + "  b: prerequisite p isn't in this run\n" + c, BLOCKED + c]
    assert blocked_alerts(d) == alerts
    world.tick_until(d, blocked + so.BLOCKED_ALERT_SECONDS + so.REFRESH_SECONDS + 1)
    assert blocked_alerts(d) == alerts + ["still blocked, nothing moved for 30 min:\n" + c]
    world.finish_on_main("q")
    world.drive(d)
    assert world.final(d) == {"b": "merged", "c": "merged"} and d.run["finished"]["how"] == "done"
    assert world.runner.roles() == ["worker", "review", "worker", "review"]


@pytest.mark.parametrize("settings", [{"slugs": ["b", "c"]}, {"targets": ["c"]}, {}], ids=["named", "target", "every-task"])
def test_a_run_stays_for_a_task_behind_one_of_its_own_that_someone_else_claimed_and_starts_it_once_that_is_done(world, settings):
    world.plan(("b",), ("c", "--after", "b"))
    d = world.driver(outside_ok=True, **settings)
    claim_on_main(world, "b")  # after the start, as a run over every task has only what was free then
    world.until_blocked(d)
    theirs = ("is in-progress outside any run on this machine, claimed 2026-12-09T10:00:00+01:00 dev@example.com a1b2c3: "
              "this run leaves it to whoever has it")
    assert blocked_alerts(d) == [BLOCKED + f"  b: it {theirs}\n  c: prerequisite b {theirs}"]
    world.finish_on_main("b")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"c": "merged"}


def test_a_task_skipped_for_a_claim_is_told_once_and_starts_once_the_claim_is_gone(world):
    world.plan(("b",))
    d = world.driver()
    world.planner.vcs.push("origin", "HEAD:refs/heads/claim/b")
    world.tick_until(d, world.clock.t + 10 * 60)
    assert blocked_alerts(d) == [BLOCKED + "  b: skipped: claimed by another run or session"]
    assert [n["text"] for n in d.run["notices"] if n["slug"] == "b"] == ["b: skipped, claimed by another run or session"]
    world.planner.vcs.push("origin", ":refs/heads/claim/b")
    world.drive(d, ticks=10)
    assert world.final(d) == {"b": "merged"}


def test_a_task_whose_worktree_couldnt_be_created_starts_once_it_can_be(world, monkeypatch):
    world.plan(("b",))
    d = world.driver()
    fixed = failing_worktree_adds(monkeypatch)
    world.until_blocked(d)
    assert world.runner.roles() == [] and "couldn't be created" in blocked_alerts(d)[0]
    fixed()
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d, ticks=10)
    assert world.final(d) == {"b": "merged"}


def test_a_wait_started_after_a_blocked_runs_alert_returns_it_at_once_and_the_next_wait_doesnt_repeat_it(world):
    world.plan(("p",), ("b", "--after", "p"))
    d = world.until_blocked(world.driver(slugs=["b"], outside_ok=True))
    world.clock.t += 5

    def waited(_):
        raise TimeoutError

    code, lines = so.watch(d.store, None, sleep=waited, clock=world.clock, is_alive=lambda pid: True)
    assert code == so.WAIT_NEEDS_YOU and lines[1] == f"- {blocked_alerts(d)[0]}"
    with pytest.raises(TimeoutError):
        so.watch(d.store, float(lines[-1].rsplit(" ", 1)[1]), sleep=waited, clock=world.clock, is_alive=lambda pid: True)


def test_the_status_of_a_run_that_moves_again_or_ends_no_longer_says_it_is_blocked(world):
    world.plan(("p",), ("b", "--after", "p"), ("q",), ("c", "--after", "q"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    moves = world.until_blocked(world.driver(run="moves", slugs=["b"], outside_ok=True))
    stops = world.until_blocked(world.driver(run="stops", slugs=["c"], outside_ok=True))
    assert moves.store.read("status.json")["blocked"] and stops.store.read("status.json")["blocked"]
    world.finish_on_main("p")
    world.clock.t += so.REFRESH_SECONDS + 1
    assert not moves.tick() and world.runner.roles() == ["worker"]
    stops.store.update_control(lambda c: c.update(stop=True))
    assert stops.tick()
    assert moves.store.read("status.json")["blocked"] is None and stops.store.read("status.json")["blocked"] is None


def test_the_users_review_sends_a_pr_left_to_them_back_through_a_fix_and_a_re_review(world, monkeypatch, capsys):
    world.plan(("a",))
    world.runner.behaviours["fix"] = world.fix()
    world.drive(world.driver(merge="none"))

    def rework():
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "rework", "a", "-m", "Rename x", "-m", "Drop y"])
        cli.main()

    busy = world.store("repo/.git/sdd-orchestrate/busy")
    busy.write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {"a": {"pr": 1, "final": None}}})
    with pytest.raises(SystemExit, match="a is in flight in run busy: rework is for a PR no run is working on"):
        rework()
    busy.write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {"a": {"pr": 1, "final": {"state": "user"}}}, "allowed": ["b"]})
    rework()
    out = capsys.readouterr().out
    assert out.startswith("posted your round 2 review on PR #1")
    assert out.endswith("; no going run covers a (busy doesn't): `sdd orchestrate start --detach a` takes it on\n")
    base = world.runs("repo/.git/sdd-orchestrate")
    for scope in ({"allowed": ["a"]}, {"targets": {"a": {}}}):
        busy.write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {}, **scope})
        assert cli.rework_taker(str(world.repo), base, "a", "1") == "run busy takes it on at its next refresh"
    busy.write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {}, "targets": {"removed": {}}})
    assert cli.rework_taker(str(world.repo), base, "a", "1").startswith("no going run covers a (busy doesn't)")
    far = world.driver("far", slugs=["a"])
    far.take_owner("a", "PR #1")
    assert cli.rework_taker(str(world.repo), base, "a", "1") == (
        f"run far on {so.socket.gethostname()} is working on PR #1 and takes your review on; "
        "if that run is gone, `git push origin :refs/sdd/owner/a` frees it")
    vcs(world.repo).push("origin", ":refs/sdd/owner/a")
    review = world.comments(1)[-1]["body"]
    assert review.startswith("<!-- sdd-review pr=1 round=2 ") and " findings=0/0/2/0 source=user -->" in review
    assert "1. Rename x\n2. Drop y" in review
    rework()  # more findings before any run took the first on: no fix answered that round yet
    more = world.comments(1)[-1]
    assert f"to be fixed with round 2's, which no fix answered yet (comment {more['id']}); no going run covers a" in capsys.readouterr().out

    second = world.drive(world.driver("two", merge="none", slugs=["a"]))
    assert world.runner.roles() == ["worker", "review", "fix", "rereview"]
    assert "round: 2" in world.runner.calls[2].prompt and f"the user's findings in PR comment {more['id']} " in world.runner.calls[2].prompt
    assert world.final(second) == {"a": "user"}
    assert sdd_refs(world) == ""


def dropped_with_a_pr(world, committed=False):
    """A run going (c keeps it so) that dropped a, with PR #1 open, after its fix agent stopped twice; `committed`: the
    first one left a commit it never pushed."""
    def stops(call):
        if committed and not (world.at(call.cwd) / "late.txt").exists():
            (world.at(call.cwd) / "late.txt").write_text("late\n")
            commit(call.cwd, "late")
        return "stopped=the checks time out"

    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=lambda call: world.open_pr(call) if "Task a," in call.prompt else "RUNNING",
                                   fix=[world.fix(), stops, stops, world.fix()], review=world.review("0/0/1/0"), rereview=world.review())
    d = world.driver(str(world.repo / ".git/sdd-orchestrate/r"), concurrency=2)
    for _ in range(4):
        d.tick()
        world.clock.t += 1
    d.run["tasks"]["a"]["inbox"].append("merge origin/main into the branch")  # what the fix agent stops on
    while not d.run["tasks"]["a"]["final"]:
        d.tick()
        world.clock.t += 1
    return d


@pytest.mark.parametrize("how", ["rework", "add"])
def test_a_dropped_task_with_an_open_pr_goes_on_with_it_by_the_command_its_notice_gives(world, monkeypatch, how):
    d = dropped_with_a_pr(world)
    assert world.final(d)["a"] == "dropped"
    assert world.pings.sent[-1].endswith(
        ': dropped: the fix agent stopped: the checks time out, twice; once what stopped it is settled, `sdd orchestrate rework a -m "<finding>"` sends '
        "PR #1 back with what to fix, or `sdd orchestrate add a --run r` takes it on as it stands while this run is going")
    world.on_main(lambda p: (p / "spec.txt").write_text("changed\n"))
    pending = d.run["tasks"]["a"]
    pending["for_fix"].append("decision=f1: fix: it is shared")
    pending["for_review"].append("decision=f2: drop: it is per process")
    pending["changed_on_main"]["spec.txt"] = sha(world.remote, "main")
    args = ["rework", "a", "-m", "Rename x"] if how == "rework" else ["add", "a", "--run", "r"]
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", *args])
    cli.main()
    world.clock.t += so.REFRESH_SECONDS + 1
    before = len(world.runner.calls)
    tick_until_merged(world, d, "a")
    assert [e["state"] for e in d.run["tasks"]["a"]["earlier"]] == ["dropped"]
    roles = [c.role for c in world.runner.calls[before:] if "Task a," in c.prompt]
    assert roles == ["fix", "rereview"]
    fix = world.runner.calls[before].prompt
    for line in ("merge origin/main into the branch", "decision=f1: fix: it is shared", "task changed on main (spec.txt)",
                 "an earlier attempt at this PR was dropped: the fix agent stopped: the checks time out, twice"):
        assert line in fix  # what the dropped attempt never applied
    assert "decision=f2: drop: it is per process" in world.runner.calls[-1].prompt
    assert ("PR 1, round: 3" in fix) == (how == "rework")
    assert any("1. Rename x" in c["body"] for c in world.comments(1)) == (how == "rework")
    assert not any("--delete a" in n["text"] for n in d.run["notices"]) and world.runner.roles().count("worker") == 2


def test_a_rework_of_a_pr_dropped_in_a_fix_round_joins_that_rounds_findings_with_the_drop_reason(world, monkeypatch, capsys):
    world.plan(("a",), ("c",))
    stops = lambda call: "stopped=the checks time out"  # noqa: E731
    world.runner.behaviours.update(worker=lambda call: world.open_pr(call) if "Task a," in call.prompt else "RUNNING",
                                   fix=[stops, stops, world.fix()], review=world.review("0/0/1/0"), rereview=world.review())
    d = world.driver(RUN_R, concurrency=2)
    tick_until_dropped(world, d, "a")
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "rework", "a", "-m", "Rename x", "-m", "Drop y"])
    cli.main()
    findings = world.comments(1)[-1]
    assert capsys.readouterr().out == (f"posted your findings on PR #1, to be fixed with round 1's, which no fix answered yet (comment {findings['id']}); "
                                       "run r takes it on at its next refresh\n")
    # A second review marker would be the only one the fix worker reads.
    assert "sdd-review" not in findings["body"] and "1. Rename x\n2. Drop y" in findings["body"]
    world.clock.t += so.REFRESH_SECONDS + 1
    before = len(world.runner.calls)
    tick_until_merged(world, d, "a")
    fix, rereview = [c for c in world.runner.calls[before:] if "Task a," in c.prompt]
    where = f"the user's findings in PR comment {findings['id']} (`sdd host comment-get 1 {findings['id']}`)"
    lines = fix.prompt.splitlines()
    assert fix.role == "fix" and "PR 1, round: 1, reviews: 501." in lines[0]
    assert lines[1:] == [
        "an earlier attempt at this PR was dropped: the fix agent stopped: the checks time out, twice: settle what caused it if it still holds",
        so.PROMPT_FINDINGS,
        f"{where}: fix every one; one that can't be done as asked, or looks wrong, is a hold, not a rejection"]
    assert f"{where} are the user's review too: re-raise one the fixes don't do as asked" in rereview.prompt.splitlines()
    assert "a: your findings are on PR #1: a fix worker takes them on" in texts(d)
    assert sdd_refs(world) == ""


@pytest.mark.parametrize("answered", [False, True], ids=["by a review", "by a final fix"])
def test_a_rework_of_a_pr_stopped_at_the_round_cap_names_the_last_review_only_when_no_fix_answered_it(world, monkeypatch, answered):
    world.plan(("a",))
    medium, low = world.review("0/0/1/0"), world.review("0/0/0/1")
    world.runner.behaviours.update(review=medium, rereview=[medium] * 4 + [low if answered else medium, world.review()], fix=world.fix(),
                                   **{"final-fix": world.fix(unfixed=1)})
    d = world.driver(slugs=["a"])
    tick_until_stopped(world, d)
    last = [c for c in world.comments(1) if c["body"].startswith("<!-- sdd-review")][-1]
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "rework", "a", "-m", "Rename x"])
    cli.main()
    review = world.comments(1)[-1]["body"]  # the last review: the only one a fix worker reads
    assert review.startswith("<!-- sdd-review pr=1 round=7 ") and "1. Rename x" in review
    named = re.findall(r"The findings of round 6's review \(comment (\d+), `sdd host comment-get 1 (\d+)`\)", review)
    assert named == ([] if answered else [(str(last["id"]),) * 2])
    before = len(world.runner.calls)
    world.drive(world.driver("two", slugs=["a"]))
    assert [c.role for c in world.runner.calls[before:]] == ["fix", "rereview"]


def tick_until_stopped(world, d):
    for _ in range(30):
        d.tick()
        if d.run["tasks"]["a"]["final"]:
            break
        world.clock.t += 1
    assert "6 rounds with findings still open" in d.run["tasks"]["a"]["final"]["reason"]


def test_the_users_findings_are_saved_before_their_request_is_deleted_and_given_once_when_the_delete_fails(world, monkeypatch):
    world.plan(("a",))
    world.runner.behaviours["review"] = lambda call: "RUNNING"
    d = world.driver()
    d.tick()
    d.tick()
    world.set_remote_ref("refs/sdd/rework/a/findings/777", sha(world.remote, "refs/heads/a"))
    push, saved = d.push, []

    def refused(refspec, *args, **kwargs):
        if refspec.startswith(":refs/sdd/rework/"):
            saved.append(d.store.read("run.json")["tasks"]["a"]["inbox"])
            return "refused"
        return push(refspec, *args, **kwargs)

    monkeypatch.setattr(d, "push", refused)
    d.take_reworks()
    d.take_reworks()
    assert len(saved) == 2 and saved[0] == saved[1] and len(saved[0]) == 1 and "PR comment 777" in saved[0][0]
    d.drop("a", "its reviewer failed")
    d.take_reworks()  # takes the PR on again, by the same request
    t = d.run["tasks"]["a"]
    assert not t["final"] and len(t["inbox"]) == 1 and len(t["for_review"]) == 1


def test_why_a_pr_was_dropped_waits_for_the_next_fix_and_starts_none_of_its_own(world):
    world.plan(("a",))
    stops = lambda call: "stopped=no disk"  # noqa: E731
    world.runner.behaviours.update(review=[stops, stops, world.review("0/0/1/0")], fix=world.fix())
    d = world.driver()
    tick_until_dropped(world, d, "a")
    add(d, "a")
    world.clock.t += so.REFRESH_SECONDS + 1
    tick_until_merged(world, d, "a")
    assert world.runner.roles() == ["worker", "review", "review", "review", "fix", "rereview"]
    assert "was dropped: the review agent stopped: no disk, twice" in world.runner.calls[4].prompt


def test_why_a_pr_was_dropped_sends_no_final_fix_to_a_review_and_reaches_each_attempt_at_it(world):
    world.plan(("a",))
    stops = lambda call: "stopped=no disk"  # noqa: E731
    world.runner.behaviours.update(review=world.review("0/0/0/1"), **{"final-fix": [stops, stops, stops, world.fix(path="a.txt", unfixed=0)]})
    d = world.driver()
    tick_until_dropped(world, d, "a")
    add(d, "a")
    world.clock.t += so.REFRESH_SECONDS + 1
    tick_until_merged(world, d, "a")
    assert world.runner.roles() == ["worker", "review"] + ["final-fix"] * 4
    for call in world.runner.calls[4:]:
        assert "was dropped: the final-fix agent stopped: no disk, twice" in call.prompt and so.PROMPT_FINDINGS not in call.prompt


@pytest.mark.parametrize("report", ["RUNNING", "unreachable=git push: Could not resolve host: github.com"], ids=["running", "waiting to run again"])
def test_what_a_fix_agent_had_at_the_drop_reaches_the_fix_after_it(world, report):
    world.plan(("a",))
    world.runner.behaviours["fix"] = [lambda call: report, world.fix()]
    d = world.driver()
    d.tick()
    d.run["tasks"]["a"]["inbox"].append("merge origin/main into the branch")
    world.clock.t += 1
    d.tick()
    d.reap("a", d.run["tasks"]["a"])
    d.drop("a", "it gained unfinished prerequisites on main")
    add(d, "a")
    tick_until_merged(world, d, "a")
    assert ["merge origin/main into the branch" in c.prompt for c in world.runner.calls if c.role == "fix"] == [True, True]


def test_a_dispute_pending_at_the_drop_is_judged_on_the_review_it_is_of_and_not_the_users_newer_one(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/1/0"), fix=[world.fix("\ndisputed=1: the cache is per process"), world.fix()],
                                   judge=[lambda call: None, lambda call: None, lambda call: "decision=1: drop: the cache is per process"])
    d = world.driver(slugs=["a"])
    tick_until_dropped(world, d, "a")
    send_back(world, "a", 1, 2)
    d = world.driver("two", slugs=["a"])
    tick_until_merged(world, d, "a")
    assert world.runner.roles() == ["worker", "review", "fix", "judge", "judge", "judge", "fix", "rereview"]
    judge, _, rereview = world.runner.calls[5:]
    assert "Read the review they are of (comment 501) and the worker's decisions (comment 502)" in judge.prompt
    assert "decision=1: drop: the cache is per process (on review comment 501)" in rereview.prompt.splitlines()


def test_a_worker_dropped_without_reporting_the_pr_it_opened_has_that_pr_sent_back_not_its_task_released(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = [lambda call: world.open_pr(call) and None, lambda call: None]
    d = world.drive(world.driver())
    assert world.final(d) == {"a": "dropped"}
    [dropped] = [p for p in world.pings.sent if p.startswith("a: dropped")]
    assert "sends PR #1 back with what to fix" in dropped and "sdd release" not in dropped


def test_what_was_pending_on_a_pr_comes_from_the_newest_record_of_it_here(world):
    def run(name, kept="tasks", **task):
        world.store(name).write("run.json", {"pid": None, "finished": 1, kept: {"a": {"pr": 1, "final": None, **task}}})

    d = world.driver()
    assert d.unapplied("a", 1)["inbox"] == []
    log = (world.tmp / "log").path
    run("dropped-it", started=10, final={"state": "dropped"}, inbox=["old"], holding="q")
    run("died-with-it", started=15, taken_at=20, inbox=["later"],
        agent={"role": "fix", "log": log, "carried": {"inbox": ["given"], "for_fix": ["hold=f1"]}})
    run("gave-it-up", started=30, final={"state": "taken"}, inbox=["not its"])
    got = d.unapplied("a", 1, {"pr": 1, "final": {"state": "dropped"}, "started": 12, "inbox": ["mine"]})
    assert (got["inbox"], got["for_fix"], got["holding"]) == (["given", "later"], ["hold=f1"], None)
    for report, again in (("stopped=no disk", ["given"]), ("checks=1a2b\nnoop=it has it", ["given"]), ("checks=1a2b\ndecisions=502", [])):
        world.backend.append_log(log, json.dumps({"type": "result", "result": report}) + "\n")  # the agent outlived its run
        assert d.unapplied("a", 1)["inbox"] == [*again, "later"]
    assert d.unapplied("a", 2) == {}  # another attempt's PR
    run("started-again", kept="let_go", started=40, final={"state": "dropped"}, holding="q2")
    assert d.unapplied("a", 1)["holding"] == "q2"


def dies_before_reading(world, role, **behaviours):
    """A run whose driver dies once its `role` agent has ended, before reading its report, and a second run over the task."""
    world.plan(("a",))
    world.runner.behaviours.update(behaviours)
    d = world.driver()
    while role not in world.runner.roles():
        d.tick()
    d.run["pid"] = None
    d.run["tasks"]["a"]["agent"]["pid"] = None  # the fake runner's pids may be live processes here
    d.save()
    return world.driver("two", slugs=["a"])


@pytest.mark.parametrize("role", ["worker", "fix"])
def test_a_hold_reported_by_an_agent_that_outlived_its_run_holds_the_pr_in_the_run_that_takes_it_on(world, role):
    behaviours = {"review": world.review("0/0/1/0")}
    if role == "worker":
        behaviours["worker"] = lambda call: (ask_q(world.at(call.cwd)), world.open_pr(call, held="q"))[1]
    else:
        def asks(call):
            ask_q(world.at(call.cwd))
            commit(call.cwd, "ask q")
            return world.fix(extra="\nheld=q")(call)
        behaviours["fix"] = asks
    taker = dies_before_reading(world, role, **behaviours)
    world.until_blocked(taker)
    assert taker.run["tasks"]["a"]["held"] == "q" and world.runner.roles()[-1] == role
    assert vcs(world.remote).cat_file_exists("main:docs/questions/open/q.md")


def test_a_run_with_no_free_slot_applies_the_outlived_agents_report_when_one_frees_before_any_new_agent(world):
    def asks(call):
        ask_q(world.at(call.cwd))
        commit(call.cwd, "ask q")
        return world.fix(extra="\nheld=q")(call)

    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[world.open_pr, world.runs_on], review=world.review("0/0/1/0"), fix=asks)
    first = world.driver("first", slugs=["a"])
    first.tick()
    taker = world.driver("two")
    taker.tick()
    for _ in range(3):
        first.tick()
        if "fix" in world.runner.roles():
            break
    first.run["pid"] = first.run["tasks"]["a"]["agent"]["pid"] = None
    first.save()
    world.clock.t += so.REFRESH_SECONDS + 1
    taker.tick()
    assert "a" not in taker.run["tasks"]
    world.ends(taker.run["tasks"]["c"]["agent"], "stopped=no disk")
    world.until_blocked(taker)
    assert taker.run["tasks"]["a"]["held"] == "q" and world.runner.roles()[-1] == "fix"


def test_the_run_that_takes_a_pr_on_doesnt_keep_the_pid_of_the_agent_whose_report_it_applies(world):
    d = world.driver()
    log = (world.tmp / "log").path
    world.backend.append_log(log, json.dumps({"type": "result", "result": "checks=1a2b"}) + "\n")
    agent = {"role": "fix", "log": log, "pid": os.getpid()}  # reused since the agent ended
    world.store("died").write("run.json", {"pid": None, "finished": 1, "tasks": {"a": {"pr": 1, "final": None, "agent": agent}}})
    assert d.unapplied("a", 1)["agent"]["pid"] is None


def test_a_dispute_reported_by_a_fix_agent_that_outlived_its_run_is_judged_before_the_re_review(world):
    taker = dies_before_reading(world, "fix", review=world.review("0/0/1/0"), fix=world.fix("\ndisputed=f1: the cache is per process"),
                                judge=lambda call: "decision=f1: drop: the cache is per process", rereview=world.review())
    world.drive(taker)
    assert world.runner.roles() == ["worker", "review", "fix", "judge", "rereview"]
    assert "f1: the cache is per process" in world.runner.calls[3].prompt and "comment 501" in world.runner.calls[3].prompt


def test_the_decisions_of_a_judge_that_outlived_its_run_reach_the_next_fix_worker_and_re_reviewer(world):
    taker = dies_before_reading(world, "judge", review=world.review("0/0/1/0"),
                                fix=[world.fix("\ndisputed=f1: the cache is per process"), world.fix()],
                                judge=lambda call: "decision=f1: fix: the cache is shared", rereview=world.review())
    world.drive(taker)
    assert world.runner.roles() == ["worker", "review", "fix", "judge", "rereview", "fix", "rereview"]
    decision = "decision=f1: fix: the cache is shared (on review comment 501)"
    assert [decision in c.prompt.splitlines() for c in world.runner.calls[4:6]] == [True, True]


def test_the_hold_lines_of_a_reviewer_that_outlived_its_run_reach_the_next_fix_worker(world):
    taker = dies_before_reading(world, "review", review=world.review("0/0/0/1", extra="\nhold=f1: whether to drop the old API"),
                                **{"final-fix": world.fix(path="a.txt", unfixed=0)})
    world.drive(taker)
    assert world.runner.roles() == ["worker", "review", "final-fix"]
    assert "hold=f1: whether to drop the old API" in world.runner.calls[2].prompt.splitlines()


@pytest.mark.parametrize("role, report", [("triage", "drop=the check fails"), ("worker", "pr=https://github.com/o/r/pull/9\nchecks=1a2b")])
def test_a_triage_verdict_or_another_prs_worker_report_isnt_applied_by_the_run_that_takes_the_pr_on(world, role, report):
    d = world.driver()
    log = (world.tmp / "log").path
    world.backend.append_log(log, json.dumps({"type": "result", "result": report}) + "\n")
    world.store("died").write("run.json", {"pid": None, "finished": 1, "tasks": {"a": {"pr": None, "final": None, "agent": {"role": role, "log": log}}}})
    assert d.unapplied("a", 1)["agent"] is None


def test_a_fix_agent_cut_short_isnt_taken_for_the_one_that_did_its_step_before_it_in_the_round(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/1/0"), fix=[world.fix(), lambda call: "RUNNING"])
    d = world.driver()
    for line in ("task changed on main", None, "question q answered"):  # the fix before the first review is of round 1 too
        d.tick()
        d.run["tasks"]["a"]["inbox"] += [line] if line else []
    d.tick()
    assert world.runner.roles() == ["worker", "fix", "review", "fix"] and "round: 1," in world.runner.calls[-1].prompt
    assert d.unapplied("a", 1, d.run["tasks"]["a"])["inbox"] == ["question q answered"]


def test_a_dropped_attempts_commits_that_were_never_pushed_hold_the_rework_until_the_user_settles_them(world):
    d = dropped_with_a_pr(world, committed=True)
    late = sha(world.repo, "a")
    send_back(world, "a", 1, 3)
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert "the local branch a has commits that aren't pushed" in world.pings.sent[-1]
    assert world.final(d)["a"] == "dropped" and sha(world.repo, "a") == late

    vcs(world.repo).push("origin", "refs/heads/a:refs/heads/a")
    world.clock.t += so.REFRESH_SECONDS + 1
    tick_until_merged(world, d, "a")


def test_a_run_from_before_runs_had_names_gets_the_commands_that_make_it_resumable(backend):
    runs = backend.runs(os.path.join(backend.root, "sdd-orchestrate"))
    base, legacy = runs.base, runs.store(None)
    legacy.write_text("driver.log", "")
    legacy.write("run.json", {"pid": None, "finished": None, "settings": {"targets": ["t"]}})
    runs.store("t").write("run.json", {"pid": None, "finished": {"how": "done"}})
    [(name, state)] = cli.unfinished_states(runs)
    assert name is None
    assert so.resume_hint(runs, name, state) == (
        f"its state is directly in {base}, from before runs had names: `cd {base} && mkdir t-2 && mv agents driver.log run.json t-2/`, "
        "then `sdd orchestrate start --detach --run t-2` resumes it")


def test_a_new_run_names_the_unfinished_runs_whose_driver_is_down(world, monkeypatch, capsys):
    world.plan(("a",))
    world.store("repo/.git/sdd-orchestrate/old").write("run.json", {"pid": None, "finished": None, "tasks": {}})
    world.store("repo/.git/sdd-orchestrate/live").write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {}})
    monkeypatch.setattr(cli, "detach", lambda cmd, cwd, log: 4242)
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--detach", "--ui-port", "0"])
    cli.main()
    err = capsys.readouterr().err
    assert ("run old didn't end and its driver isn't running: `sdd orchestrate start --detach --run old` resumes it; "
            "until then, a run that covers its tasks takes their PRs on") in err
    assert "run live" not in err


def test_independent_tasks_that_change_one_spec_run_together(world):
    world.on_main(lambda p: sdd("spec", "store", "--title", "Store", cwd=p))
    world.plan(("a", "--spec", "store"), ("b", "--spec", "store"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(concurrency=2)
    d.tick()
    assert set(d.run["tasks"]) == {"a", "b"}


@under_a_directory_or_at_the_top
def test_a_task_changed_on_main_reaches_its_next_fix_worker_but_its_own_claim_does_not(world):
    world.plan(("a",))
    world.runner.behaviours.update(worker=[world.open_pr], review=[world.review(), world.review()], fix=world.fix())
    d = world.driver(merge="none")
    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()  # the claim reached main: no change to report
    assert world.runner.roles() == ["worker", "review"]

    task = os.path.normpath(f"{world.data}/tasks/in-progress/a.md")

    def change(p):
        path = p / task
        path.write_text(path.read_text() + "\n- Also log it.\n")

    world.on_main(change)
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    fix = next(c for c in world.runner.calls if c.role == "fix")
    assert f"task changed on main ({task}): fetch and implement against it" in fix.prompt


def change_spec(world, *specs):
    def change(p):
        for spec in specs:
            path = p / f"docs/specs/{spec}.md"
            path.write_text(path.read_text() + "\n- Also log it.\n")
    world.on_main(change, f"change {', '.join(specs)}")


def changed_notices(d):
    return [n for n in d.run["notices"] if "changed on main" in n["text"]]


def test_a_spec_change_merged_before_the_claim_and_first_seen_with_it_sends_no_fix_round(world):
    world.on_main(lambda p: sdd("spec", "store", "--title", "Store", cwd=p))
    world.plan(("a", "--spec", "store"))

    def worker(call):  # another task's PR changed the spec and merged just before this claim
        change_spec(world, "store")
        return world.runs_on(call)

    world.runner.behaviours.update(worker=worker, fix=world.fix())
    d = world.driver()
    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()  # sees the claim and the change while the worker is still at work, its branch not pushed
    finish_running_worker(world, d, "a", world.runner.calls[0])
    world.drive(d)
    assert world.runner.roles() == ["worker", "review"] and world.final(d) == {"a": "merged"}
    assert changed_notices(d) == []


def test_a_spec_change_merged_while_the_worker_had_not_pushed_reaches_the_fix_round_after_its_pr(world):
    world.on_main(lambda p: sdd("spec", "store", "--title", "Store", cwd=p))
    world.plan(("a", "--spec", "store"))
    world.runner.behaviours.update(worker=world.runs_on, fix=world.fix())
    d = world.driver(merge="none")
    d.tick()
    change_spec(world, "store")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()  # sees the claim and the change, before the branch is pushed
    finish_running_worker(world, d, "a", world.runner.calls[0])
    world.drive(d)
    assert world.runner.roles()[:2] == ["worker", "fix"]
    assert "task changed on main (docs/specs/store.md): fetch and implement against it" in world.runner.calls[1].prompt
    assert [n["text"] for n in changed_notices(d)] == ["a: its task or spec changed on main; a fix worker gets the change"]


def test_a_fix_round_names_only_the_changed_files_the_branch_does_not_have(world):
    world.on_main(lambda p: (sdd("spec", "s1", "--title", "S1", cwd=p), sdd("spec", "s2", "--title", "S2", cwd=p)))
    world.plan(("a", "--spec", "s1", "--spec", "s2"))

    def worker(call):
        change_spec(world, "s1")
        return world.open_pr(call)

    world.runner.behaviours.update(worker=worker, fix=world.fix())
    d = world.driver(merge="none")
    d.tick()
    change_spec(world, "s2")  # after the push: the branch has s1's change, not this one
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)  # its first refresh sees both changes
    fix = world.runner.calls[1]
    assert fix.role == "fix" and "task changed on main (docs/specs/s2.md): fetch and implement against it" in fix.prompt


def test_a_disputed_finding_is_decided_before_the_re_review_and_both_sides_hear_of_it(world):
    world.plan(("a",))
    world.runner.behaviours.update(
        review=[world.review("0/0/1/0", risk="medium")],
        fix=world.fix(extra="\ndisputed=f1: the cache is per process, not shared"),
        judge=lambda call: "decision=f1: drop: the cache is per process",
        rereview=world.review())
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "fix", "judge", "rereview"]
    judge, rereview = world.runner.calls[3:5]
    assert "f1: the cache is per process, not shared" in judge.prompt and "comment 501" in judge.prompt
    assert "decision=f1: drop: the cache is per process (on review comment 501)" in rereview.prompt.splitlines()
    assert world.final(d) == {"a": "merged"}


def test_a_judges_fix_decision_keeps_the_pr_from_approval_until_a_fix_applies_it(world):
    world.plan(("a",))
    world.runner.behaviours.update(
        review=[world.review("0/0/1/0", risk="medium")],
        fix=[world.fix(extra="\ndisputed=f1: the cache is per process, not shared"), world.fix()],
        judge=lambda call: "decision=f1: fix: the cache is shared through redis",
        rereview=world.review())  # a re-review that doesn't raise f1 again
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "fix", "judge", "rereview", "fix", "rereview"]
    fix = world.runner.calls[5]
    assert "A finding that comes in the prompt" in fix.prompt and "decision=f1: fix: the cache is shared through redis (on review comment 501)" in fix.prompt.splitlines()
    assert ", decisions: 502 " in fix.prompt or ", decisions: 502." in fix.prompt  # where the finding the decision is on is spelled out
    assert world.final(d) == {"a": "merged"}


def test_a_hold_on_a_low_reaches_the_final_fix(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=[world.review("0/0/0/1", extra="\nhold=f1: whether to drop the old API")],
                                   **{"final-fix": world.fix(path="a.txt", unfixed=0)})
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "final-fix"]
    assert "hold=f1: whether to drop the old API" in world.runner.calls[2].prompt.splitlines()


@pytest.mark.parametrize("findings, role", [("0/0/1/0", "fix"), ("0/0/0/1", "final-fix")])
def test_what_comes_in_while_a_review_waits_for_its_fix_goes_with_that_fix_and_to_a_review(world, findings, role):
    world.plan(("a",))
    failed = "a check the repo requires failed (lint): read its output on the PR and fix the cause"

    def review_then_a_failed_check(call):
        text = world.review(findings, risk="medium")(call)
        d.run["tasks"]["a"]["inbox"].append(failed)
        return text

    world.runner.behaviours.update(review=[review_then_a_failed_check], **{role: world.fix(path="a.txt", unfixed=0)})
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", role, "rereview"]  # a final fix small enough to land still gets its review
    fix = world.runner.calls[2]
    assert failed in fix.prompt.splitlines() and so.PROMPT_FINDINGS in fix.prompt.splitlines()
    assert world.final(d) == {"a": "merged"}


def test_a_fix_attempt_that_fails_hands_its_lines_to_the_next(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=[world.review("0/0/0/1", extra="\nhold=f1: whether to drop the old API")],
                                   **{"final-fix": [lambda call: None, world.fix(path="a.txt", unfixed=0)]})
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "final-fix", "final-fix"]
    assert all("hold=f1: whether to drop the old API" in c.prompt.splitlines() for c in world.runner.calls[2:])


FAILED_CHECK = "a check the repo requires failed (lint): read its output on the PR and fix the cause"


def review_then_inbox(world, d, findings="0/0/0/0", extra=""):
    """A review whose round gets a finding in the prompt meanwhile: with no findings of its own, a prompt-only round."""
    def reviewer(call):
        text = world.review(findings, risk="medium", extra=extra)(call)
        d().run["tasks"]["a"]["inbox"].append(FAILED_CHECK)
        return text
    return reviewer


def noop(world, d=None, push=False, inbox=None):
    """A fix agent that reports its prompt's findings need no change; `push` has it push a commit anyway, `inbox` puts a
    finding in the task's inbox for the next round."""
    def fixer(call):
        if push:
            (world.at(call.cwd) / "noop.txt").write_text("x\n")
            commit(call.cwd, "x")
            push_head(call.cwd)
        if inbox:
            d().run["tasks"]["a"]["inbox"].append(inbox)
        return f"checks={sha(call.cwd)}\nnoop=the check passes on the branch's head"
    return fixer


def noop_notices(d):
    return [n["text"] for n in d.run["notices"] if "noop=" in n["text"] or "need no change" in n["text"]]


def test_prompt_only_fix_rounds_that_report_noop_twice_end_their_rounds_and_the_pr_goes_on(world):
    world.plan(("a",))
    holder = {}
    d = lambda: holder["d"]  # noqa: E731
    world.runner.behaviours.update(review=[review_then_inbox(world, d)], fix=[noop(world, d, inbox="a second failed check"), noop(world)])
    holder["d"] = world.driver()
    world.drive(holder["d"])
    assert world.runner.roles() == ["worker", "review", "fix", "fix"]
    assert "a second failed check" in world.runner.calls[3].prompt.splitlines()
    assert world.final(holder["d"]) == {"a": "merged"}
    assert holder["d"].run["tasks"]["a"]["report"].count("noop=the check passes on the branch's head") == 2
    assert noop_notices(holder["d"]) == ["a: the fix agent found the findings in its prompt need no change: the check passes on the branch's head"] * 2


def test_a_fix_agent_that_stops_twice_still_drops_the_task(world):
    world.plan(("a",))
    holder = {}
    world.runner.behaviours.update(review=[review_then_inbox(world, lambda: holder["d"])], fix=lambda call: "stopped=nothing to do")
    holder["d"] = world.driver()
    world.drive(holder["d"])
    assert world.runner.roles() == ["worker", "review", "fix", "fix"]
    assert holder["d"].run["tasks"]["a"]["final"]["reason"] == "the fix agent stopped: nothing to do, twice"


@pytest.mark.parametrize("findings, extra, push, why", [
    ("0/0/1/0", "", False, "the round wasn't one of findings that came in the prompt alone"),
    ("0/0/0/0", "\nhold=f1: whether to drop the old API", False, "the round carried a hold or a judge's fix decision"),
    ("0/0/0/0", "", True, "the branch's head moved from "),
])
def test_a_noop_from_a_round_it_doesnt_fit_is_a_failed_attempt_and_the_next_fix_gets_the_lines_again(world, findings, extra, push, why):
    world.plan(("a",))
    holder = {}
    world.runner.behaviours.update(review=[review_then_inbox(world, lambda: holder["d"], findings, extra)], fix=[noop(world, push=push), world.fix()])
    holder["d"] = world.driver()
    world.drive(holder["d"])
    assert world.runner.roles() == ["worker", "review", "fix", "fix", "rereview"]
    first, again = world.runner.calls[2:4]
    assert again.prompt.startswith(first.prompt + "\nThis is the 2nd attempt") and FAILED_CHECK in again.prompt.splitlines()
    [notice] = noop_notices(holder["d"])
    assert notice.startswith("a: the fix agent reported noop=the check passes on the branch's head, but " + why)
    assert "noop=the check passes on the branch's head" not in holder["d"].run["tasks"]["a"]["report"]


def test_a_noop_from_a_round_that_carried_a_judges_fix_decision_is_a_failed_attempt(world):
    world.plan(("a",))
    world.runner.behaviours.update(
        review=[world.review("0/0/1/0", risk="medium")],
        fix=[world.fix(extra="\ndisputed=f1: the cache is per process, not shared"), noop(world), world.fix()],
        judge=lambda call: "decision=f1: fix: the cache is shared through redis",
        rereview=world.review())
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "fix", "judge", "rereview", "fix", "fix", "rereview"]
    assert world.runner.calls[6].prompt.startswith(world.runner.calls[5].prompt + "\nThis is the 2nd attempt")
    [notice] = noop_notices(d)
    assert "but the round carried a hold or a judge's fix decision" in notice


def test_a_prompt_only_round_that_stopped_on_the_network_keeps_its_kind_when_run_again(world):
    world.plan(("a",))
    holder = {}
    world.runner.behaviours.update(review=[review_then_inbox(world, lambda: holder["d"])],
                                   fix=[lambda call: "unreachable=git fetch: Could not resolve host: github.com", noop(world)])
    holder["d"] = world.driver()
    world.drive(holder["d"])
    assert world.runner.roles() == ["worker", "review", "fix", "fix"]
    assert world.final(holder["d"]) == {"a": "merged"}


def test_a_step_that_fails_unexpectedly_goes_to_triage_which_can_drop_the_task(world):
    world.plan(("a",))

    def bad_review(call):
        world.comment(1, "<!-- sdd-review pr=1 round=1 commit=x -->\n\nNo counts.")
        return "review=1"

    world.runner.behaviours.update(review=bad_review, triage=lambda call: "drop=the review marker has no counts")
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker", "review", "triage"]
    triage = world.runner.calls[2].prompt
    log = triage.split("its output is in ", 1)[1].split(".log", 1)[0] + ".log"
    assert "has no findings=" in d.store.read_text(os.path.relpath(log, d.store.dir))
    assert d.run["tasks"]["a"]["final"]["reason"] == "triage: the review marker has no counts"


def test_a_fetch_that_fails_is_tried_again_after_a_pause_and_the_run_goes_on_unnoticed(world):
    world.plan(("a",))
    d = world.driver()
    world.cut_remote()
    world.on_sleep = world.restore_remote
    d.tick()
    assert world.slept == [so.FETCH_RETRY_SECONDS[0]]
    assert world.runner.roles() == ["worker"]
    assert world.pings.sent == []


def test_a_resume_with_the_remote_out_of_reach_pings_once_and_waits_for_it_without_starting_agents(world):
    world.plan(("a",))
    world.driver()
    world.cut_remote()
    d = world.make_driver()
    d.resume()
    d.tick()
    assert world.slept == list(so.FETCH_RETRY_SECONDS) * 2
    assert world.runner.roles() == []
    [ping] = world.pings.sent
    assert ping.startswith("origin is out of reach (fatal: ")
    world.restore_remote()
    world.drive(d)
    assert world.final(d) == {"a": "merged"}
    assert any(n["text"].startswith("origin is reachable again after ") for n in d.run["notices"])


def test_an_agent_that_stopped_on_the_network_gets_the_same_step_again_once_the_remote_is_back(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = [lambda call: "unreachable=sdd start a --merge: error connecting to api.github.com",
                                         lambda call: "stopped=claim PR open, unmerged: error connecting to api.github.com", world.open_pr]
    d = world.driver()
    d.tick()
    assert world.runner.roles() == ["worker"]  # the remote is taken as out of reach until a fetch gets through
    world.drive(d)
    assert world.final(d) == {"a": "merged"}
    workers = [c for c in world.runner.calls if c.role == "worker"]
    assert len(workers) == 3 and len({c.prompt for c in workers}) == 1
    assert "worker" not in d.run["tasks"]["a"]["attempts"]
    assert [p for p in world.pings.sent if "out of reach" in p] == [  # one ping for both: the user hears of a flaky network once an hour
        "origin is out of reach (sdd start a --merge: error connecting to api.github.com): the run starts nothing until a refresh can fetch again"]


def test_a_fix_worker_that_stopped_on_the_network_gets_what_the_driver_sent_it_again(world):
    world.plan(("a",))
    world.runner.behaviours["fix"] = [lambda call: "unreachable=git push: Could not resolve host: github.com", world.fix()]
    d = world.driver()
    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()  # sees the claim on main, so what changes on main next is a change to the task

    def change(p):  # a scope change reaches the task's next fix worker once: nothing on main says it again
        task = p / "docs/tasks/in-progress/a.md"
        task.write_text(task.read_text() + "\n- [ ] Also handles b.\n")

    world.on_main(change)
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    first, again = [c for c in world.runner.calls if c.role == "fix"][:2]
    assert "task changed on main (" in first.prompt and again.prompt == first.prompt


def test_an_agent_that_keeps_stopping_on_the_network_while_fetches_work_counts_as_failing(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "unreachable=gh: error connecting to api.github.com"
    d = world.driver()
    world.drive(d)
    assert world.runner.roles() == ["worker"] * (so.UNREACHABLE_REDOS + 2)
    assert world.final(d) == {"a": "dropped"}
    assert any(p.startswith("a: dropped: ") for p in world.pings.sent)  # its claim and branch wait on the user now


def limit_pings(world):
    return [p for p in world.pings.sent if "usage limit" in p]


def step(world, d, seconds=0):
    world.clock.t += seconds
    assert not d.tick(), "the run ended"


def step_until(world, d, done, ticks=20):
    for _ in range(ticks):
        if done():
            return
        step(world, d, so.REFRESH_SECONDS + 1)
    raise AssertionError(f"not there after {ticks} passes; agents so far: {world.runner.roles()}")


def test_the_usage_limit_makes_the_run_wait_for_its_reset_and_go_on_with_the_same_steps_one_first(world, monkeypatch, capsys):
    world.plan(("a",), ("b",), ("c",))
    reset = world.clock.t + 1800

    def cut_short(call):
        world.claim_and_branch(call)
        commit_aside(call.cwd, "half of it")
        (world.at(call.cwd) / "half.txt").write_text("x\n")
        return on_limit(reset)

    world.runner.behaviours["worker"] = [cut_short, lambda call: on_limit(reset), lambda call: "RUNNING", world.open_pr, world.open_pr]
    d = world.driver(concurrency=2)
    step(world, d)
    step(world, d, 1)
    when = so.local_time(reset)
    assert limit_pings(world) == [f"the agents' account is at its usage limit ({WEEKLY}): the run starts no agent, tries one again at {when} and goes on "
                                  "by itself once the limit is over; waiting: a, b"]
    while world.clock.t + so.REFRESH_SECONDS + 1 < reset:
        step(world, d, so.REFRESH_SECONDS + 1)
    assert world.runner.roles() == ["worker"] * 2
    status = d.store.read("status.json")
    assert (status["usage_limit"]["try_at"], status["usage_limit"]["trying"], status["blocked"]) == (reset, None, None)
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "status"])
    cli.print_status(d.store, False)
    assert f"waiting on the usage limit for {round((world.clock.t - 1_000_001) / 60)} min ({WEEKLY}): starts no agent until {when}\n" in capsys.readouterr().out

    world.clock.t = reset
    step(world, d)
    step(world, d, 60)
    a, b, again = world.runner.calls
    assert again.prompt == (f"{a.prompt}\nThe agent before you on this step was cut short by the account's usage limit, not by a failure of the step. "
                            f"The worktree holds its work, to continue from: uncommitted files: 1, commits since origin/main: {sha(a.cwd)[:7]} half of it.")
    assert again.cwd == a.cwd and d.store.read("status.json")["usage_limit"]["trying"] == "a"
    (world.at(a.cwd) / "half.txt").unlink()
    world.ends(d.run["tasks"]["a"]["agent"], world.push_pr(a))
    step(world, d)
    assert [c.role for c in world.runner.calls[3:]] == ["review", "worker"]
    assert world.runner.calls[4].prompt.startswith(b.prompt) and world.runner.calls[4].cwd == b.cwd
    assert "the usage limit is over after 31 min: the run goes on" in [n["text"] for n in d.run["notices"]]
    world.drive(d)
    assert world.final(d) == {"a": "merged", "b": "merged", "c": "merged"}
    assert not any("worker" in t["attempts"] for t in d.run["tasks"].values())
    assert len(limit_pings(world)) == 1 and d.store.read("status.json")["usage_limit"] is None


@pytest.mark.parametrize("late", [False, True], ids=["no reset time", "a reset that is late"])
def test_a_limit_that_still_holds_is_tried_again_every_hour_however_often(world, late):
    world.plan(("a",))
    tries, started = so.ATTEMPTS + so.UNREACHABLE_REDOS + 2, []

    def worker(call):
        started.append(world.clock.t)
        return on_limit(1_000_000 if late else None) if len(started) <= tries else world.open_pr(call)

    world.runner.behaviours["worker"] = worker
    d = world.driver()
    world.drive(d, ticks=800, step=60)
    assert world.final(d) == {"a": "merged"}
    waits = [b - a for a, b in zip(started, started[1:])]
    assert len(waits) == tries and all(so.USAGE_LIMIT_RETRY_SECONDS <= w <= so.USAGE_LIMIT_RETRY_SECONDS + 120 for w in waits)
    assert len(limit_pings(world)) == 1 and len([n for n in d.run["notices"] if "usage limit" in n["text"]]) == 2


def test_while_the_limit_holds_running_agents_and_merges_go_on_and_no_next_step_starts(world):
    world.plan(("a",), ("b",), ("c",), ("d",))
    world.host.wait = True
    world.runner.behaviours["worker"] = lambda call: world.open_pr(call) if "Task a," in call.prompt else world.runs_on(call)
    d = world.driver(concurrency=3)
    for _ in range(3):
        step(world, d, so.REFRESH_SECONDS + 1)
    assert world.requested() == [1]
    world.ends(d.run["tasks"]["b"]["agent"], on_limit())
    step(world, d)
    assert limit_pings(world)[0].endswith("; waiting: b; still running: c")
    c = d.run["tasks"]["c"]["agent"]
    world.ends(c, world.push_pr(next(call for call in world.runner.calls if call.session == c["session"])))
    world.land(1)
    started = len(world.runner.calls)
    for _ in range(5):
        step(world, d, so.REFRESH_SECONDS + 1)
    assert world.final(d) == {"a": "merged", "b": None, "c": None}  # d, next in line, isn't picked
    assert len(world.runner.calls) == started and d.run["tasks"]["c"]["pr"] == 2 and d.run["usage_limit"]


def test_a_fix_worker_the_limit_cut_short_runs_again_with_what_it_carried(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=world.review("0/0/1/0", extra="\nhold=which key?"), fix=[lambda call: on_limit(), world.fix()])
    d = world.driver()
    world.drive(d, ticks=120)
    first, again = [c for c in world.runner.calls if c.role == "fix"]
    assert "hold=which key?" in first.prompt and again.prompt.startswith(first.prompt + "\nThe agent before you on this step was cut short")
    assert world.final(d) == {"a": "merged"}


@pytest.mark.parametrize("reported", [True, False])
def test_an_agent_that_did_its_step_before_the_limit_ended_it_has_done_it(world, reported):
    world.plan(("a",))

    def review(call):
        report = world.review("0/0/1/0", extra="\nnote=seen")(call)
        return on_limit(said=report if reported else None)

    world.runner.behaviours.update(review=review, fix=world.fix())
    d = world.driver()
    world.drive(d, ticks=120)
    assert world.runner.roles() == ["worker", "review", "fix", "rereview"]
    assert ("note=seen" in d.run["tasks"]["a"]["report"]) == reported
    assert world.final(d) == {"a": "merged"}


def test_a_triage_the_limit_cut_short_runs_again_and_the_failed_merge_waits_for_it(world, monkeypatch):
    world.plan(("a",))
    asked = []

    def pr_state(pr):
        asked.append(world.clock.t)
        return "no idea"

    world.runner.behaviours["triage"] = [lambda call: on_limit(), lambda call: "RUNNING"]
    d = world.driver()
    with monkeypatch.context() as m:
        m.setattr(world.host, "pr_state", pr_state)
        world.host.wait = True
        step_until(world, d, lambda: world.runner.roles().count("triage") == 2, ticks=40)  # the hour a limit without a reset waits
        step(world, d, so.REFRESH_SECONDS + 1)
        assert len(asked) == 1 and world.final(d) == {"a": None}
    first, again = [c for c in world.runner.calls if c.role == "triage"]
    assert again.prompt == first.prompt + "\nThe agent before you on this step was cut short by the account's usage limit, not by a failure of the step."
    world.land(1)
    world.ends(d.run["tasks"]["a"]["agent"], "retry=the host was confused")
    world.drive(d)
    assert world.final(d) == {"a": "merged"}


def test_a_step_that_fails_while_the_limit_holds_gets_its_triage_once_it_is_over(world, monkeypatch):
    world.plan(("a",), ("b",))
    world.host.wait = True

    def worker(call):
        again = "Task b," in call.prompt and world.runner.roles().count("worker") > 2
        return world.open_pr(call) if "Task a," in call.prompt else world.push_pr(call) if again else world.runs_on(call)

    world.runner.behaviours.update(worker=worker, triage=lambda call: "retry=transient")
    d = world.driver(concurrency=2)
    step_until(world, d, lambda: world.requested() == [1])
    with monkeypatch.context() as m:
        m.setattr(world.host, "pr_state", lambda pr: "no idea")
        world.ends(d.run["tasks"]["b"]["agent"], on_limit())
        for _ in range(5):
            step(world, d, so.REFRESH_SECONDS + 1)
        assert d.run["tasks"]["a"]["redo_triage"]
    assert sorted(world.runner.roles()) == ["review", "worker", "worker"] and world.final(d) == {"a": None, "b": None}
    world.host.wait = False
    world.land(1)
    world.drive(d)
    assert world.runner.roles().count("triage") == 1 and world.final(d) == {"a": "merged", "b": "merged"}


@pytest.mark.parametrize("ended_while_down", [False, True])
def test_a_driver_restarted_at_the_usage_limit_waits_for_its_reset(world, ended_while_down):
    world.plan(("a",))
    reset = world.clock.t + 1800
    world.runner.behaviours["worker"] = [lambda call: "RUNNING", world.open_pr]
    d = world.driver()
    step(world, d)
    if not ended_while_down:
        world.ends(d.run["tasks"]["a"]["agent"], on_limit(reset))
        step(world, d)
    else:
        world.ends(d.run["tasks"]["a"]["agent"], on_limit(reset))
    again = world.make_driver()
    again.resume()
    while world.clock.t + so.REFRESH_SECONDS + 1 < reset:
        step(world, again, so.REFRESH_SECONDS + 1)
    assert world.runner.roles() == ["worker"] and len(limit_pings(world)) == 1
    world.clock.t = reset
    world.drive(again)
    assert world.final(again) == {"a": "merged"} and len(limit_pings(world)) == 1


@pytest.mark.parametrize("later", [None, 7200], ids=["no reset time", "a later reset"])
def test_another_agent_that_ends_on_the_limit_doesnt_postpone_the_next_try(world, later):
    world.plan(("a",), ("b",))
    world.runner.behaviours["worker"] = world.runs_on
    d = world.driver(concurrency=2)
    step(world, d)
    reset = world.clock.t + 1800
    world.ends(d.run["tasks"]["a"]["agent"], on_limit(reset))
    step(world, d, 60)
    world.ends(d.run["tasks"]["b"]["agent"], on_limit(later and world.clock.t + later))
    step(world, d, 60)
    assert d.run["usage_limit"]["try_at"] == reset


def test_a_driver_down_past_the_hour_after_a_try_that_hit_the_limit_tries_again_at_once(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = [lambda call: on_limit(), lambda call: "RUNNING", world.open_pr]
    d = world.driver()
    step(world, d)
    step(world, d, 1)
    step(world, d, so.USAGE_LIMIT_RETRY_SECONDS)
    world.ends(d.run["tasks"]["a"]["agent"], on_limit())
    world.clock.t += so.USAGE_LIMIT_RETRY_SECONDS + 1
    again = world.make_driver()
    again.resume()
    step(world, again)
    step(world, again, 1)
    assert world.runner.roles()[:3] == ["worker"] * 3


def test_the_limit_of_an_agent_whose_task_leaves_the_run_before_its_log_is_read_holds_for_the_others(world):
    world.plan(("a",), ("b",), ("c",))
    world.runner.behaviours["worker"] = world.runs_on
    d = world.driver(concurrency=2)
    step(world, d)
    step(world, d, so.REFRESH_SECONDS + 1)  # sees the claims, so a release is news
    world.ends(d.run["tasks"]["a"]["agent"], on_limit())
    world.on_main(lambda p: (p / "docs/tasks/in-progress/a.md").rename(p / "docs/tasks/todo/a.md"), "release a")
    step(world, d, so.REFRESH_SECONDS + 1)
    assert world.final(d)["a"] == "dropped" and d.run["usage_limit"]
    world.ends(d.run["tasks"]["b"]["agent"], world.push_pr(world.runner.calls[1]))
    step(world, d, so.REFRESH_SECONDS + 1)
    assert world.runner.roles() == ["worker"] * 2 and "c" not in d.run["tasks"]


@pytest.mark.parametrize("log, limit, report", [
    (on_limit(1797746400), {"message": WEEKLY, "resets_at": 1797746400}, None),
    (on_limit(said="review=12\nfindings=0/0/0/0"), {"message": WEEKLY, "resets_at": None}, "review=12\nfindings=0/0/0/0"),
    ([*on_limit(1797746400), ended("pr=1")], None, "pr=1"),
    ([ended(f"stopped={WEEKLY} (usage_limit_reached)")], None, f"stopped={WEEKLY} (usage_limit_reached)"),
    ([{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 5}},
      {**ended("API Error: overloaded"), "subtype": "success", "is_error": True, "api_error_status": 529, "api_error": "overloaded_error"}],
     None, "API Error: overloaded"),
], ids=["limit", "limit after the report", "limit, then a result", "a report that mentions a limit", "another API error"])
def test_the_usage_limit_is_read_from_the_final_event_of_an_agents_log(tmp_path, log, limit, report):
    path = tmp_path / "log"
    path.write_text(log_lines(log))
    assert so.ClaudeRunner.usage_limit(str(path)) == limit
    assert so.ClaudeRunner.result(str(path)) == report


def test_a_merge_request_the_network_cut_off_waits_for_the_remote_instead_of_going_to_the_user(world):
    world.plan(("a",))
    world.fake.outage("pr_merge", 2)  # both of sdd's attempts
    d = world.driver()
    world.drive(d)
    assert world.final(d) == {"a": "merged"}
    assert "triage" not in world.runner.roles()
    assert len(world.host_calls("pr-merge")) == 3 and any("out of reach" in n["text"] for n in d.run["notices"])


def test_stop_lets_the_running_agent_finish_and_ends_the_run_without_a_next_step(world):
    world.plan(("a",), ("b",))
    d = world.driver()
    d.tick()
    d.store.update_control(lambda c: c.update(stop=True))
    world.drive(d)
    assert world.runner.roles() == ["worker"]
    assert d.run["finished"]["how"] == "stopped"
    assert d.run["tasks"]["a"]["final"]["state"] == "stopped"
    assert blocked_alerts(d) == [] and "## Never started\n- b: the run ended before it started\n" in report_of(d)


def test_a_branch_that_conflicts_with_main_goes_to_a_fix_worker_before_it_merges(world):
    world.plan(("a",))
    world.runner.behaviours.update(review=[review_after_main_moved(world, "a.txt", "someone else\n")], fix=world.fix())
    d = world.driver()
    world.drive(d)
    fixes = [c for c in world.runner.calls if c.role == "fix"]
    assert "merge origin/main into the branch: it conflicts in a.txt" in fixes[0].prompt
    # These fix workers never resolve it, so after the cap the PR goes to the user.
    assert len(fixes) == so.MERGE_RETURN_CAP
    assert d.run["tasks"]["a"]["final"]["reason"] == f"the host turned the merge back {so.MERGE_RETURN_CAP + 1} times, last: conflict"


def test_two_in_flight_prs_that_conflict_with_each_other_are_one_notice(world):
    world.on_main(lambda p: (p / "shared.txt").write_text("base\n"), "add shared.txt")
    world.plan(("a",), ("b",))

    def worker(call):
        (world.at(call.cwd) / "shared.txt").write_text(call.prompt.split("Task ", 1)[1].split(",", 1)[0] + "\n")
        return world.open_pr(call)

    world.runner.behaviours.update(worker=worker, review=lambda call: "RUNNING")
    d = world.driver(concurrency=2)
    for _ in range(3):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    d.status()
    d.status()
    assert [n["text"] for n in d.run["notices"] if "conflict in" in n["text"]] == [
        "a and b conflict in shared.txt: the one that lands second comes back from the host for a fix"]


def test_a_detached_start_sets_the_run_up_and_leaves_it_to_a_child_that_resumes_it(world, monkeypatch):
    world.plan(("a",))
    spawned = []
    monkeypatch.setattr(cli, "detach", lambda cmd, cwd, log: spawned.append((cmd, cwd)) or 4242)
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--detach", "--merge", "low", "--ui-port", "0", "--agent-command", "fake-agent"])
    cli.main()
    run_state = world.store("repo/.git/sdd-orchestrate/all").read("run.json")
    assert (run_state["pid"], run_state["settings"]["merge"], run_state["allowed"]) == (None, "low", ["a"])
    assert run_state["tasks"] == {}  # the parent started no agent
    [(cmd, cwd)] = spawned
    assert (cmd[1:], cwd) == ([str(BIN / "sdd-orchestrate"), "start", "--run", "all", "--ui-port", "0", "--agent-command", "fake-agent"], str(world.repo))


def test_a_run_takes_its_models_from_the_flags_then_the_repos_config_then_the_defaults(world, monkeypatch):
    world.plan(("a",))
    sdd("init", "--model-default", "claude-opus-5-5", "--model-light", "haiku", cwd=world.repo)
    monkeypatch.setattr(cli, "detach", lambda cmd, cwd, log: 4242)
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--detach", "--model-light", "sonnet-5-5", "--ui-port", "0"])
    cli.main()
    run_state = world.store("repo/.git/sdd-orchestrate/all").read("run.json")
    assert run_state["settings"]["models"] == {"default": "claude-opus-5-5", "light": "sonnet-5-5", "stronger": so.DEFAULT_MODELS["stronger"]}


def test_a_start_with_a_bad_input_fails_before_anything_detaches(world, monkeypatch):
    monkeypatch.setattr(cli, "detach", lambda *a: pytest.fail("detached"))
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "start", "--detach", "--target", "nope"])
    with pytest.raises(SystemExit, match="not tasks on main: nope"):
        cli.main()


def test_wait_returns_on_the_first_blocking_notice_after_it_started_with_the_command_for_the_next_wait(backend):
    store = backend.store(os.path.join(backend.root, "r"))
    store.write("run.json", {"pid": 42, "finished": None, "tasks": {"a": {"pr": 7}},
                             "notices": [{"at": 5, "text": "b: dropped: before the wait", "slug": "b", "blocking": True}]})

    def later(_):
        run = store.read("run.json")
        run["notices"] += [{"at": 11, "text": "a: picked", "slug": "a", "blocking": False},
                           {"at": 12, "text": "a: dropped: the worker agent stalled, twice", "slug": "a", "blocking": True}]
        store.write("run.json", run)

    assert so.watch(store, 10, sleep=later, is_alive=lambda pid: True) == (so.WAIT_NEEDS_YOU, [
        "run r needs you:", "- a: dropped: the worker agent stalled, twice (PR #7)", "next: sdd orchestrate wait --run r --since 12"])


def test_wait_tells_a_driver_that_died_from_a_run_that_ended(backend):
    store = backend.store(os.path.join(backend.root, "r"))
    store.write("run.json", {"pid": 42, "finished": None, "notices": []})
    store.write_text("driver.log", "tick\nTraceback (most recent call last):\nKeyError: 'pr'\n")
    code, lines = so.watch(store, 0, is_alive=lambda pid: False)
    assert code == so.WAIT_DRIVER_GONE and "  KeyError: 'pr'" in lines and "resume: sdd orchestrate start --detach --run r" in lines

    def ends_as_it_exits(pid):  # the driver writes the run's end, then exits
        store.write("run.json", {"pid": 42, "finished": {"at": 1, "how": "done"}, "notices": []})
        return False

    store.write("run.json", {"pid": 42, "finished": None, "notices": []})
    assert so.watch(store, 0, is_alive=ends_as_it_exits) == (so.WAIT_ENDED, ["run r done", "report: sdd orchestrate report --run r"])

    store.write("run.json", {"pid": None, "finished": None, "notices": []})  # a detached start, until its child resumes the run
    clock = [0]
    code, _ = so.watch(store, 0, sleep=lambda s: clock.__setitem__(0, clock[0] + 30), clock=lambda: clock[0], is_alive=lambda pid: True)
    assert code == so.WAIT_DRIVER_GONE and clock[0] == so.STARTING_SECONDS + 30


def test_the_commands_reach_a_run_through_its_control_file(world, monkeypatch, capsys):
    world.plan(("a",))
    store = world.store("repo/.git/sdd-orchestrate/x")
    store.write("run.json", {"pid": None, "finished": None})
    store.write("status.json", {"settings": {"merge": "none", "concurrency": 1}, "finished": None, "stopping": False, "pid": None,
                                "in_flight": [{"slug": "a", "step": "worker", "round": None, "pr": None, "paused": False}], "held": [], "queue": [],
                                "done": [], "notices": [{"text": "a: started", "blocking": False}]})

    def orchestrate(*args):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", *args])
        cli.main()
        return capsys.readouterr().out

    orchestrate("pause", "a")
    orchestrate("stop", "--now")
    assert store.control() == {"paused": ["a"], "stop": True, "stop_now": True}
    assert "a\tworker" in orchestrate("status") and "- a: started" in orchestrate("status")


def concurrency(d, n):
    """What `sdd orchestrate concurrency` leaves for the driver."""
    d.store.update_control(lambda c: c.update(concurrency=n))


def test_concurrency_reaches_a_going_run_through_its_control_file_saying_what_it_replaces(world, monkeypatch, capsys):
    store = world.store(RUN_R)
    store.write("run.json", {"pid": None, "finished": None, "settings": {"concurrency": 1}})

    def orchestrate(*args):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "concurrency", *args])
        cli.main()

    with pytest.raises(SystemExit, match="1 or more"):
        orchestrate("0")
    assert store.control() == {}
    orchestrate("3", "--run", "r")
    orchestrate("2")
    assert store.control() == {"concurrency": 2}
    assert capsys.readouterr().out.splitlines() == ["asked run r to run 3 tasks at once (now 1); it applies it at its next pass",
                                                    "asked run r to run 2 tasks at once (now 3); it applies it at its next pass"]
    store.write("run.json", {"pid": None, "finished": {"at": 1, "how": "done"}})
    with pytest.raises(SystemExit, match="run r is finished"):
        orchestrate("4")
    assert store.control() == {"concurrency": 2}


def test_a_raised_concurrency_is_applied_at_the_next_pass_without_a_refresh_and_picks_another_task(world):
    world.plan(("a",), ("b",))
    world.runner.behaviours.update(worker=[world.runs_on, world.runs_on])
    d = world.driver()
    d.tick()
    assert [s for s, _ in d.tasks()] == ["a"]
    refreshed = d.last_refresh

    concurrency(d, 2)
    world.clock.t += 1  # so that a refresh in this pass would change `last_refresh`
    d.tick()
    assert [s for s, _ in d.tasks()] == ["a", "b"]
    assert d.last_refresh == refreshed
    assert d.store.control() == {}
    assert "concurrency 2, was 1" in [n["text"] for n in d.run["notices"]]
    assert d.store.read("status.json")["settings"]["concurrency"] == 2


def test_a_lowered_concurrency_stops_nothing_and_picks_again_only_once_in_flight_is_below_it(world):
    world.plan(("a",), ("b",), ("c",))
    world.runner.behaviours.update(worker=[world.runs_on, world.runs_on, world.open_pr])
    d = world.driver(concurrency=2)
    d.tick()
    agents = {s: t["agent"]["pid"] for s, t in d.tasks()}
    workers = dict(zip("ab", world.runner.calls))
    assert list(agents) == ["a", "b"]

    concurrency(d, 1)
    d.tick()
    assert {s: t["agent"]["pid"] for s, t in d.tasks()} == agents and set(agents.values()) <= world.runner.running

    def end(slug):
        finish_running_worker(world, d, slug, workers[slug])
        for _ in range(10):
            d.tick()
            if d.run["tasks"][slug]["final"]:
                return
            world.clock.t += so.REFRESH_SECONDS + 1
        raise AssertionError(f"{slug} never ended")

    end("a")
    assert d.run["tasks"]["a"]["final"]["state"] == "merged"
    assert "c" not in d.run["tasks"]  # `b` alone fills the one slot
    end("b")
    world.drive(d)
    assert world.final(d) == {"a": "merged", "b": "merged", "c": "merged"}


def test_a_changed_concurrency_is_kept_by_a_resumed_run_and_by_the_ended_one_started_again(world, monkeypatch):
    world.plan(("a",))
    start_detached(world, monkeypatch, "a", "--run", "r")
    first = world.make_driver(RUN_R)
    first.resume()
    concurrency(first, 3)
    first.tick()

    resumed = world.make_driver(RUN_R)
    assert resumed.settings["concurrency"] == 3
    resumed.resume()
    world.drive_and_stop(resumed)

    start_detached(world, monkeypatch, "--run", "r")
    assert world.make_driver(RUN_R).settings["concurrency"] == 3


def add(d, *slugs):
    """What `sdd orchestrate add` leaves for the driver."""
    d.store.update_control(lambda c: c.update(add=c.get("add", []) + list(slugs)))


def added_notices(d):
    return [n["text"] for n in d.run["notices"] if n["text"].startswith(("added", "not added", "Not added"))]


def test_add_checks_the_slugs_against_main_and_reaches_a_going_run_through_its_control_file(world, monkeypatch, capsys):
    store = world.store(RUN_R)
    store.write("run.json", {"pid": None, "finished": None})
    world.plan(("a",), ("b",), ("c",))  # on main, not in the user's checkout

    def orchestrate(*args):
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", *args])
        cli.main()

    with pytest.raises(SystemExit, match="not tasks on main: nope"):
        orchestrate("add", "b", "nope")
    assert store.control() == {}
    orchestrate("add", "b")
    orchestrate("add", "c", "b", "--run", "r")
    assert store.control() == {"add": ["b", "c"]}
    assert capsys.readouterr().out.splitlines() == ["asked run r to add b; it takes them at its next pass",
                                                    "asked run r to add c, b; it takes them at its next pass"]
    store.update_control(lambda c: c.update(stop=True))
    with pytest.raises(SystemExit, match="run r is stopping"):
        orchestrate("add", "a")
    store.write("run.json", {"pid": None, "finished": {"at": 1, "how": "done"}})
    with pytest.raises(SystemExit, match="run r is finished"):
        orchestrate("add", "a")
    assert store.control() == {"add": ["b", "c"], "stop": True}


def test_added_targets_follow_the_runs_own_with_what_they_wait_on_and_their_re_plan_limit_counts_from_the_add(world):
    world.plan(("a",), ("t", "--after", "a"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(targets=["t"], replan_limit=1)
    d.tick()
    world.plan(("x",), ("y",), ("u", "--after", "x", "y"))  # after the run's last refresh, and past the limit already
    add(d, "u", "a")
    d.tick()
    assert (list(d.run["targets"]), d.settings["targets"]) == (["t", "u"], ["t", "u"])
    assert d.run["targets"]["u"]["baseline"] == ["u", "x", "y"] and not d.run["targets"]["u"]["paused"]
    assert {slug: target for slug, target, _ in d.candidates()} == {"x": "u", "y": "u"}
    assert added_notices(d) == ["added u as a target. Not added: a is in the run already"]

    world.on_main(lambda p: (sdd("new", "z1", "--title", "z1", cwd=p), sdd("new", "z2", "--title", "z2", cwd=p), sdd("dep", "add", "u", "z1", "z2", cwd=p)))
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["targets"]["u"]["paused"]

    world.plan(("w",))
    d.store.update_control(lambda c: c.update(targets=["t"], add=["w"]))
    d.tick()
    assert list(d.run["targets"]) == ["t", "w"]


def test_tasks_added_to_a_run_over_named_tasks_join_its_list_and_their_needs_dont_skip_them(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(slugs=["a"], concurrency=3)
    d.tick()
    world.plan(("n", "--needs", "user"), ("m",))
    add(d, "n")
    add(d, "m")
    d.tick()
    assert d.run["allowed"] == ["a", "n", "m"] and set(d.run["tasks"]) == {"a", "n", "m"}
    assert d.settings["slugs"] == ["a"]


def test_an_add_leaves_out_tasks_done_in_the_run_or_another_going_run_has_but_takes_one_another_run_also_covers(world):
    world.plan(("h",), ("d",), ("a",), ("z",))
    claim_on_main(world, "h")
    world.store("busy").write("run.json", {"pid": os.getpid(), "finished": None, "tasks": {"h": {"pr": 7, "final": None}}})
    world.on_main(lambda p: (p / "docs/tasks/todo/d.md").rename(p / "docs/tasks/done/2026-01-01/d.md"), "d done")
    world.driver("other", slugs=["z"])  # going, over z
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(slugs=["a"], concurrency=2)
    d.tick()
    add(d, "d", "a", "h", "z", "gone")
    d.tick()
    assert d.run["allowed"] == ["a", "z"] and set(d.run["tasks"]) == {"a", "z"}
    assert added_notices(d) == ["added z. Not added: d is done already; a is in the run already; h belongs to run busy (PR #7), which is going: "
                                "this run leaves it to that one; gone isn't a task on main"]

    d.store.update_control(lambda c: c.update(stop=True, add=["x"]))
    d.tick()
    assert added_notices(d)[-1] == "not added, the run is stopping: x"


def test_an_add_leaves_out_tasks_in_the_runs_scope_that_havent_started(world):
    world.plan(("b",), ("a", "--after", "b"), ("t", "--after", "a"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(targets=["t"])
    d.tick()
    add(d, "a", "t")
    d.tick()
    assert set(d.run["tasks"]) == {"b"} and list(d.run["targets"]) == ["t"] and d.settings["targets"] == ["t"]
    assert added_notices(d) == ["not added: a is in the run already; t is in the run already"]

    world.plan(("c",))
    d = world.driver("named", slugs=["c", "a"], outside_ok=True)
    d.tick()
    add(d, "a")
    d.tick()
    assert "a" not in d.run["tasks"] and d.run["allowed"] == ["c", "a"] and "added" not in d.run


def test_a_task_an_ended_run_held_that_is_released_to_todo_is_added_to_a_run_over_every_task_and_picked(world):
    first = held_by_an_ended_run(world)
    world.plan(("c",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # c keeps the run going
    d = world.driver("every", concurrency=2)
    d.tick()
    assert "a" not in d.run["tasks"]
    # The user releases a: closes its PR, removes what its attempt left, answers q and moves a back to todo.
    world.host.found["a"] = []
    vcs(world.repo).worktree_remove(first.run["tasks"]["a"]["worktree"])
    vcs(world.repo).branch_delete("a")
    vcs(world.repo).push("origin", ":refs/heads/a", retry=False)
    world.on_main(lambda p: (answer_q(p), (p / "docs/tasks/in-progress/a.md").rename(p / "docs/tasks/todo/a.md")), "release a")
    add(d, "a")
    d.tick()
    assert added_notices(d) == ["added a"]
    assert d.run["tasks"]["a"]["agent"] and "Task a," in world.runner.calls[-1].prompt


def test_tasks_added_once_the_budget_is_spent_dont_start_and_the_notice_says_so(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(budget={"tasks": 1}, concurrency=2)
    d.tick()
    world.plan(("b",))
    add(d, "b")
    d.tick()
    assert added_notices(d) == ["added b. The run's budget is spent: the added tasks won't start"]
    assert world.runner.roles() == ["worker"] and "b" not in d.run["tasks"]


def test_a_pr_of_an_added_task_that_the_user_sends_back_is_taken_on_by_the_run(world):
    world.plan(("c",))
    world.runner.behaviours.update(worker=lambda call: world.open_pr(call) if "Task a," in call.prompt else "RUNNING",  # c keeps the run going
                                   fix=world.fix())
    d = world.driver(merge="none", slugs=["c"], concurrency=2)
    d.tick()
    world.plan(("a",))
    add(d, "a")
    for _ in range(4):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert world.final(d)["a"] == "user"

    send_back(world, "a", 1, 2)
    d.tick()
    assert "round: 2" in next(c for c in world.runner.calls if c.role == "fix").prompt
    assert sdd_refs(world, "refs/sdd/rework/*") == ""


def test_a_target_added_to_a_run_takes_on_the_answered_hold_it_waits_on_as_a_start_would(world):
    world.plan(("a",), ("c",))
    world.runner.behaviours.update(worker=[asks_and_holds(world), lambda call: "RUNNING"], fix=world.fix())
    world.drive(world.driver("first", slugs=["a"]))  # ends with a's PR held
    world.on_main(answer_q, "answer q")
    world.plan(("t", "--after", "a"))
    d = world.driver(targets=["c"], concurrency=2)  # a free slot for a's PR
    d.tick()
    assert "a" not in d.run["tasks"]
    add(d, "t")
    d.tick()
    assert d.run["tasks"]["a"]["pr"] == 1 and world.runner.roles()[-1] == "fix"


def test_a_run_over_every_task_lists_the_tasks_new_on_main_with_the_add_that_takes_them_in_until_they_are_added(world, capsys):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver()
    d.tick()
    world.plan(("n", "--needs", "user"), ("m",))
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    status = d.store.read("status.json")
    assert (status["new_on_main"], status["add_new_on_main"]) == (["m", "n"], "sdd orchestrate add --run state m n")
    assert "\n## New on main since the run started\n`sdd orchestrate add --run state m n` takes them in.\n\n- m\n- n\n" in so.report(status, [])
    cli.print_status(d.store, False)
    assert "  new on main: m, n (`sdd orchestrate add --run state m n` takes them in)\n" in capsys.readouterr().out

    add(d, "n")
    d.tick()
    status = d.store.read("status.json")
    assert (status["new_on_main"], status["add_new_on_main"]) == (["m"], "sdd orchestrate add --run state m")
    assert {q["slug"]: q["waits"] for q in status["queue"]} == {"n": "next free slot"}
    d.run["finished"] = {"at": world.clock(), "how": "done"}
    assert d.status()["add_new_on_main"] is None


@pytest.mark.parametrize("how", ["start", "targets", "add"])
def test_a_target_with_needs_is_picked_wherever_it_was_named_but_a_task_with_needs_in_a_targets_plan_is_not(world, how):
    world.plan(("a",), ("t", "--needs", "user"), ("n", "--needs", "user"), ("u", "--after", "n"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(targets=["a", "u"] + (["t"] if how == "start" else []), concurrency=3, outside_ok=True)
    d.tick()
    if how == "targets":
        d.store.update_control(lambda c: c.update(targets=["a", "u", "t"]))
    elif how == "add":
        add(d, "t")
    d.tick()
    assert set(d.run["tasks"]) == {"a", "t"}
    assert {s: why for s, _, why in d.candidates()} == {"n": "needs user"}


def needs_notices(d):
    return [n["text"] for n in d.run["notices"] if n["blocking"] and " skipped for their needs " in n["text"]]


def test_a_target_held_up_by_a_task_skipped_for_its_needs_pings_once_and_an_add_of_the_task_lets_the_run_take_it(world):
    world.plan(("a",), ("n", "--needs", "user"), ("m", "--after", "n"), ("t", "--after", "m"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # a keeps the run going
    d = world.driver(targets=["a", "t"], concurrency=2, outside_ok=True)
    d.tick()
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    text = "target t is held up by tasks skipped for their needs (n needs user): `sdd orchestrate add n --run state` names it, so the run takes it"
    assert (world.pings.sent, needs_notices(d)) == ([text], [text])
    assert d.store.read("status.json")["notices"][-1]["text"] == text

    add(d, "n")
    d.tick()
    assert set(d.run["tasks"]) == {"a", "n"} and d.run["targets"]["t"]["needs"] is None
    assert world.pings.sent == [text]


def test_no_needs_notice_for_a_paused_target_a_stopping_run_or_a_task_in_progress_outside_the_run(world):
    world.plan(("a",), ("t", "--after", "a"), ("p", "--needs", "user"), ("u", "--after", "p"))
    claim_on_main(world, "p")
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # a keeps the run going
    d = world.driver(targets=["t", "u"], replan_limit=0, outside_ok=True)
    d.tick()
    world.on_main(lambda p: (sdd("new", "n", "--title", "n", "--needs", "user", cwd=p), sdd("dep", "add", "t", "n", cwd=p)))
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["targets"]["t"]["paused"] and d.run["targets"]["t"]["needs"] == [["n", ["user"]]] and needs_notices(d) == []

    d.store.update_control(lambda c: c.update({"continue": ["t"], "stop": True}))
    d.tick()
    assert not d.run["targets"]["t"]["paused"] and d.run["tasks"]["a"]["agent"] and needs_notices(d) == []


def test_a_task_a_run_over_every_task_skips_for_its_needs_is_taken_once_added(world):
    world.plan(("a",), ("n", "--needs", "user"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(concurrency=2)
    d.tick()
    assert set(d.run["tasks"]) == {"a"}
    add(d, "n")
    d.tick()
    assert set(d.run["tasks"]) == {"a", "n"} and added_notices(d) == ["added n"] and d.run["allowed"] == ["a", "n"]


def test_a_run_blocked_on_a_task_skipped_for_its_needs_says_so_and_once_stopped_a_restart_naming_it_takes_it(world, monkeypatch):
    world.plan(("n", "--needs", "user"), ("t", "--after", "n"))
    start_detached(world, monkeypatch, "--target", "t", "--run", "r", "--allow-outside-prereqs")
    first = world.make_driver(RUN_R)
    first.resume()
    world.until_blocked(first)
    assert first.run["tasks"] == {}
    alert = BLOCKED + "  n: needs user\n  t: prerequisite n is skipped: it needs user"
    text = "target t is held up by tasks skipped for their needs (n needs user): `sdd orchestrate add n --run r` names it, so the run takes it"
    assert blocked_alerts(first) == [alert] and needs_notices(first) == [text] and world.pings.sent == [alert, text]
    first.store.update_control(lambda c: c.update(stop=True))
    world.drive_and_stop(first)
    assert first.run["finished"]["how"] == "stopped"

    # The stored scope is checked again, and the flag of the first start isn't stored.
    restart = "sdd orchestrate start --detach --run r --target t n"
    with pytest.raises(SystemExit, match=r"t waits on prerequisites outside the run:\n  n: skipped for its needs \(user\) \(name it too\)\n"):
        start_detached(world, monkeypatch, "--run", "r")
    start_detached(world, monkeypatch, *restart.split()[3:])
    again = world.make_driver(RUN_R)
    again.resume()
    again.tick()
    assert set(again.run["tasks"]) == {"n"}


def test_a_targets_own_needs_show_neither_in_the_skipped_section_nor_in_what_holds_it_up(world):
    world.plan(("a",), ("t", "--needs", "user", "--after", "a"))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"
    d = world.driver(targets=["t"])
    d.tick()
    status = d.status()
    assert {q["slug"]: q["waits"] for q in status["queue"]} == {"t": "prerequisite a"}
    report = so.report(status, [])
    assert "Skipped for their needs" not in report and "Target t: not reached. Held up by: t (prerequisite a)." in report


def going_run_has(world, slug):
    """Run all-3, going here, works on the task's PR #7."""
    claim_on_main(world, slug)
    world.store("repo/.git/sdd-orchestrate/all-3").write("run.json", {"pid": os.getpid(), "finished": None,
                                                                      "tasks": {slug: {"pr": 7, "final": None}}})


HELD_BY_ALL_3 = "  d: belongs to run all-3 (PR #7), which is going: this run leaves it to that one (wait for it, or pass --allow-outside-prereqs)\n"


def test_a_start_refuses_a_task_waiting_on_prerequisites_outside_the_run_with_what_starts_each_and_leaves_nothing_behind(world, monkeypatch):
    world.plan(("a",), ("e", "--needs", "user"), ("d",), ("c", "--after", "a", "e", "d"))
    going_run_has(world, "d")
    runs = world.runs("repo/.git/sdd-orchestrate")

    with pytest.raises(SystemExit) as e:
        start_detached(world, monkeypatch, "c", "--merge", "low")
    assert str(e.value) == ("sdd orchestrate: c waits on prerequisites outside the run:\n"
                            "  a: todo, not in the run (name it too, or use --target c)\n" + HELD_BY_ALL_3 +
                            "  e: todo, not in the run, and skipped for its needs (user) (name it too)\n"
                            "or pass --allow-outside-prereqs to start anyway: the run waits for them")
    # A target's plan is in scope, yet its `needs` still skip e, and naming d wouldn't take it from all-3.
    with pytest.raises(SystemExit) as e:
        start_detached(world, monkeypatch, "--target", "c")
    assert str(e.value) == ("sdd orchestrate: c waits on prerequisites outside the run:\n" + HELD_BY_ALL_3 +
                            "  e: skipped for its needs (user) (name it too)\n"
                            "or pass --allow-outside-prereqs to start anyway: the run waits for them")
    with pytest.raises(SystemExit) as e:
        start_detached(world, monkeypatch, "c", "a", "e", "d")
    assert str(e.value) == ("sdd orchestrate: c waits on prerequisites outside the run:\n" + HELD_BY_ALL_3 +
                            "or pass --allow-outside-prereqs to start anyway: the run waits for them")
    assert runs.entries() == [("all-3", True)]
    assert len(vcs(world.repo).worktree_list()) == 1

    start_detached(world, monkeypatch, "c", "a", "e", "--allow-outside-prereqs")
    assert runs.entries() == [("all-3", True), ("c", True)]
    assert world.make_driver("repo/.git/sdd-orchestrate/c").run["allowed"] == ["c", "a", "e"]


def test_a_start_takes_a_task_whose_prerequisite_an_ended_run_left_in_progress_when_the_run_covers_it(world):
    first = held_by_an_ended_run(world)
    world.plan(("b", "--after", "a"))
    with pytest.raises(so.Error, match=r"^b waits on prerequisites outside the run:\n  a: in-progress, not in the run \(name it too, or use --target b\)\n"):
        world.driver("second", slugs=["b"])
    assert world.driver("second", targets=["b"]).covers("a")
    # Started again by its name, the run that left it takes it on.
    assert world.driver("first", slugs=["b"], left=so.left_unfinished(first.run)).covers("a")


def left_out_of_reach(cant, verb, who="run first"):
    return (f"b waits on prerequisites outside the run:\n  a: was left in progress by {who} (PR #1), which ended: this run can't take its PR on: "
            f"{cant} (wait for it, or pass --allow-outside-prereqs)\nor pass --allow-outside-prereqs to {verb} anyway: the run waits for them")


FAR_HOLDS_IT = "run far on elsewhere holds the lock of PR #1"


def test_a_start_refuses_a_task_whose_prerequisite_an_ended_run_left_while_another_machines_run_holds_its_lock(world):
    first = held_by_an_ended_run(world)
    world.plan(("b", "--after", "a"))
    lock_from(world, "a", "elsewhere:far")
    again = {"run": "first", "slugs": ["a", "b"], "left": so.left_unfinished(first.run)}
    # Out of scope too, naming it or targeting b wouldn't take it from the run that has it.
    for scope in ({"targets": ["b"]}, {"slugs": ["b"]}, {"slugs": ["a", "b"]}, again):
        with pytest.raises(so.Error) as e:
            world.driver(**{"run": "second", **scope})
        assert str(e.value) == left_out_of_reach(FAR_HOLDS_IT, "start", "this run's earlier start" if scope is again else "run first")
    world.delete_remote_ref("refs/sdd/owner/a")
    assert world.driver("second", targets=["b"]).covers("a")
    assert world.driver(**again).run["take_on"] == ["a"]


def test_a_run_started_again_refuses_a_task_whose_prerequisite_it_left_and_a_going_run_here_has_unless_that_one_holds_it(world):
    first = held_by_an_ended_run(world)
    world.plan(("b", "--after", "a"))
    world.on_main(answer_q, "answer q")
    world.clock.t += 60
    second = world.driver("second", slugs=["a"])
    assert second.run["tasks"]["a"]["owner_ref"] == "refs/sdd/owner/a"

    def again():
        return world.driver("first", slugs=["a", "b"], left=so.left_unfinished(first.run))

    def refused():
        with pytest.raises(so.Error) as e:
            again()
        assert str(e.value) == ("b waits on prerequisites outside the run:\n  a: belongs to run second (PR #1), which is going: this run leaves it "
                                "to that one (wait for it, or pass --allow-outside-prereqs)\nor pass --allow-outside-prereqs to start anyway: the run waits for them")

    refused()
    world.delete_remote_ref("refs/sdd/owner/a")
    refused()  # second still works on it, so first wouldn't take it on even with the lock free
    second.run["tasks"]["a"]["held"] = "q"
    second.save()
    lock_from(world, "a", "elsewhere:far")
    refused()
    world.delete_remote_ref("refs/sdd/owner/a")
    assert again().run["tasks"]["a"]["pr"] == 1


@pytest.mark.parametrize("prs, cant", [([], "it has no open PR"), ([1, 9], "it has several open PRs (#1, #9)")])
def test_a_start_refuses_a_task_whose_prerequisite_an_ended_run_left_without_a_single_open_pr(world, prs, cant):
    held_by_an_ended_run(world)
    world.plan(("b", "--after", "a"))
    world.host.found["a"] = prs
    with pytest.raises(so.Error) as e:
        world.driver("second", targets=["b"])
    assert str(e.value) == left_out_of_reach(cant, "start")
    world.fake.outage("pr_find")  # the host can't tell
    assert world.driver("second", targets=["b"]).covers("a")


def orchestrate_add(world, monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "add", "--run", "r", *args])
    cli.main()


def test_an_add_refuses_a_task_waiting_on_prerequisites_outside_the_run_unless_they_are_added_too_or_allowed(world, monkeypatch):
    world.plan(("x",), ("y", "--after", "x"), ("a",), ("f", "--after", "a"), ("d",), ("c", "--after", "d"), ("p",), ("q", "--after", "p"),
               ("u",), ("v", "--after", "u"), ("k",), ("l", "--after", "k"))
    # In progress outside any going run: an add takes on the PR an ended run left to the user, unless another run holds its lock.
    world.drive_and_stop(world.driver("repo/.git/sdd-orchestrate/first", merge="none", slugs=["u", "k"]))
    lock_from(world, "k", "elsewhere:far")
    world.runner.behaviours["worker"] = world.runs_on
    d = world.driver(RUN_R, slugs=["x"])
    d.tick()  # x in progress, in this run
    going_run_has(world, "d")
    claim_on_main(world, "p")  # a session's claim, with no PR to take on
    fetch_head = sha(d.orch, "FETCH_HEAD")

    with pytest.raises(SystemExit) as e:
        orchestrate_add(world, monkeypatch, "f")
    assert str(e.value) == ("sdd orchestrate: f waits on prerequisites outside the run:\n  a: todo, not in the run (add it too)\n"
                            "or pass --allow-outside-prereqs to add anyway: the run waits for them")
    with pytest.raises(SystemExit) as e:
        orchestrate_add(world, monkeypatch, "c", "d")
    assert str(e.value) == ("sdd orchestrate: c waits on prerequisites outside the run:\n" + HELD_BY_ALL_3 +
                            "or pass --allow-outside-prereqs to add anyway: the run waits for them")
    for given in (["q"], ["q", "p"]):  # adding p too doesn't take it from the session
        with pytest.raises(SystemExit) as e:
            orchestrate_add(world, monkeypatch, *given)
        assert str(e.value) == ("sdd orchestrate: q waits on prerequisites outside the run:\n"
                                "  p: is in-progress outside any run on this machine, claimed 2026-12-09T10:00:00+01:00 dev@example.com a1b2c3: "
                                "this run leaves it to whoever has it (wait for it, or pass --allow-outside-prereqs)\n"
                                "or pass --allow-outside-prereqs to add anyway: the run waits for them")
    with pytest.raises(SystemExit) as e:
        orchestrate_add(world, monkeypatch, "l", "k")
    assert str(e.value) == ("sdd orchestrate: l waits on prerequisites outside the run:\n"
                            "  k: is in-progress, claimed by run far on elsewhere, which this machine can't check: "
                            "this run leaves it to whoever has it (wait for it, or pass --allow-outside-prereqs)\n"
                            "or pass --allow-outside-prereqs to add anyway: the run waits for them")
    assert d.store.control() == {}
    orchestrate_add(world, monkeypatch, "f", "a")
    orchestrate_add(world, monkeypatch, "y")
    host = so.socket.gethostname()
    for holder in (None, f"{host}:first", f"{host}:r"):  # u's lock is nobody's, the ended run's, this run's
        world.delete_remote_ref("refs/sdd/owner/u")
        if holder:
            lock_from(world, "u", holder)
        orchestrate_add(world, monkeypatch, "v", "u")
    orchestrate_add(world, monkeypatch, "c", "--allow-outside-prereqs")
    assert d.store.control() == {"add": ["f", "a", "y", "v", "u", "c"]}
    # The adds read locks in r's orchestrator worktree, whose FETCH_HEAD its driver reads.
    assert sha(d.orch, "FETCH_HEAD") == fetch_head


def test_an_add_refuses_a_task_whose_prerequisite_an_ended_run_left_while_another_machines_run_holds_its_lock(world, monkeypatch):
    held_by_an_ended_run(world, "repo/.git/sdd-orchestrate/first")
    world.on_main(answer_q, "answer q")
    world.plan(("b", "--after", "a"), ("x",))
    d = world.driver(RUN_R, slugs=["x"])
    lock_from(world, "a", "elsewhere:far")
    for given in (["b", "a"], ["b"]):
        with pytest.raises(SystemExit) as e:
            orchestrate_add(world, monkeypatch, *given)
        assert str(e.value) == "sdd orchestrate: " + left_out_of_reach(FAR_HOLDS_IT, "add")
    world.delete_remote_ref("refs/sdd/owner/a")
    orchestrate_add(world, monkeypatch, "b", "a")
    assert d.store.control() == {"add": ["b", "a"]}


def test_an_add_to_a_run_with_targets_refuses_a_target_whose_plan_has_a_task_skipped_for_its_needs(world, monkeypatch):
    world.plan(("t",), ("n", "--needs", "user"), ("u", "--after", "n"))
    d = world.driver(RUN_R, targets=["t"])
    with pytest.raises(SystemExit) as e:
        orchestrate_add(world, monkeypatch, "u")
    assert str(e.value) == ("sdd orchestrate: u waits on prerequisites outside the run:\n  n: skipped for its needs (user) (add it too)\n"
                            "or pass --allow-outside-prereqs to add anyway: the run waits for them")
    orchestrate_add(world, monkeypatch, "u", "n")
    assert d.store.control() == {"add": ["u", "n"]}


# --- a driver that dies, and merges the host holds (found by test_orchestrate_dst.py) -------


def tick_apart(world, d, times):
    for _ in range(times):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1


def dies_in_tick(world, d, monkeypatch):
    """The driver dies at the end of its next pass, before saving it; a new one resumes the run."""
    def dies():
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(d, "write_status", dies)
        with pytest.raises(KeyboardInterrupt):
            d.tick()
    again = world.make_driver()
    again.resume()
    return again


def merging(world, monkeypatch):
    """A run of one task whose PR the host was asked to merge and holds."""
    world.plan(("a",))
    world.host.wait = True
    d = world.driver()
    tick_apart(world, d, 3)
    assert world.requested() == [1] and d.run["tasks"]["a"]["merging"]
    return d


def test_a_merge_the_driver_died_right_after_is_reported_as_merged_not_as_someone_elses_change(world, monkeypatch):
    world.plan(("a",))
    d = world.driver()
    tick_apart(world, d, 2)
    again = world.drive(dies_in_tick(world, d, monkeypatch))
    assert world.merged() == [1] and world.final(again) == {"a": "merged"}


@pytest.mark.fake_only
def test_a_driver_that_dies_after_removing_a_merged_tasks_worktree_still_ends_the_run(world, monkeypatch):
    world.plan(("a",))
    d = world.driver()
    tick_apart(world, d, 2)
    world.fake.outage("pr_merge")
    tick_apart(world, d, 1)
    assert d.run["tasks"]["a"]["queued"] and not world.merged()
    world.fake.restore()
    again = world.drive(dies_in_tick(world, d, monkeypatch))
    assert world.final(again) == {"a": "merged"}


def test_a_commit_pushed_while_the_host_holds_the_merge_has_it_withdrawn_and_the_pr_left_to_the_user(world, monkeypatch):
    d = merging(world, monkeypatch)
    commit_aside(d.worktree("a"), "after the merge was asked")
    push_head(d.worktree("a"))
    d.tick()
    assert world.requested() == [] and world.final(d) == {"a": "user"}
    assert d.run["tasks"]["a"]["final"]["reason"].startswith("the branch moved past the approved commit ")


def test_a_pr_dropped_while_the_host_holds_its_merge_has_it_withdrawn(world, monkeypatch):
    d = merging(world, monkeypatch)

    def odd(pr):
        raise Error("gh: unexpected reply")

    monkeypatch.setattr(world.host, "pr_state", odd)
    world.runner.behaviours["triage"] = lambda call: "drop=odd"
    d.tick()
    d.tick()
    assert world.requested() == [] and world.final(d) == {"a": "dropped"}


@pytest.mark.parametrize("refusal, state", [("a check failed", None), ("odd", "user")])
def test_a_merge_asked_by_a_driver_that_died_is_withdrawn_when_the_host_refuses_to_merge_again(world, monkeypatch, refusal, state):
    world.plan(("a",))
    world.host.wait = True
    world.runner.behaviours["fix"] = lambda call: "RUNNING"
    d = world.driver()
    tick_apart(world, d, 2)
    again = dies_in_tick(world, d, monkeypatch)
    assert world.requested() == [1]
    if state:
        def refuse(pr, head=None):
            raise Error("gh: unexpected reply")

        monkeypatch.setattr(world.host, "pr_merge", refuse)
    else:
        world.fail(1, "unit-tests")
    again.tick()
    assert world.requested() == [] and world.final(again) == {"a": state}


@pytest.mark.fake_only
def test_a_merge_asked_by_a_driver_that_died_before_saving_it_is_withdrawn_when_the_run_is_stopped(world, monkeypatch):
    world.plan(("a",))
    world.host.wait = True
    d = world.driver()
    tick_apart(world, d, 2)
    world.fake.outage("pr_merge")
    tick_apart(world, d, 1)
    world.fake.restore()
    again = dies_in_tick(world, d, monkeypatch)
    t = again.run["tasks"]["a"]
    assert world.requested() == [1] and t["queued"] and not t["merging"]
    stop(world, again)
    assert world.requested() == [] and world.final(again) == {"a": "stopped"}


@pytest.mark.fake_only
def test_a_driver_that_dies_as_its_pick_makes_the_worktree_picks_the_task_again(world, monkeypatch):
    world.plan(("a",))
    d = world.driver()
    add = d.vcs.worktree_add

    def add_then_die(*args, **kwargs):
        add(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(d.vcs, "worktree_add", add_then_die)
    with pytest.raises(KeyboardInterrupt):
        d.tick()
    again = world.make_driver()
    again.resume()
    world.drive(again)
    assert world.final(again) == {"a": "merged"}


def test_a_driver_that_dies_while_shipping_a_holds_question_holds_the_pr_after_a_restart(world, monkeypatch):
    d = holds_on_its_branch(world)
    create = world.host.pr_create

    def die_on_the_ship(base, head, title, body):
        if head.startswith("ship/"):
            raise KeyboardInterrupt
        return create(base, head, title, body)

    with monkeypatch.context() as m:
        m.setattr(world.host, "pr_create", die_on_the_ship)
        with pytest.raises(KeyboardInterrupt):
            tick_apart(world, d, 2)
    world.cut_remote()
    again = world.make_driver()
    again.resume()
    assert again.run["unreachable"] and "q" not in again.questions  # the copy made for the ship isn't taken for main's
    world.restore_remote()
    again.tick()
    assert again.run["tasks"]["a"]["held"] == "q" and "triage" not in world.runner.roles()


def test_a_second_hold_before_a_refresh_doesnt_ship_the_first_ones_question_again(world):
    world.plan(("a",), ("b",))

    def worker(call):
        slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
        if slug == "b":
            return world.runs_on(call)
        ask_q(world.at(call.cwd))
        return world.open_pr(call, held="q")

    world.runner.behaviours["worker"] = worker
    d = world.driver(concurrency=2)
    tick_apart(world, d, 1)
    d.tick()
    assert d.run["tasks"]["a"]["held"] == "q"
    world.on_main(answer_q, "answer q")
    call = next(c for c in world.runner.calls if "Task b," in c.prompt)
    wt = world.at(call.cwd)
    path = wt / sdd("ask", "r", "--title", "Which?", "--task", "b", "--blocks", "b", cwd=wt).strip()
    path.write_text(path.read_text().replace("## Question\n", "## Question\n\nWhich?\n").replace("## Context\n", "## Context\n\nSee b.\n"))
    world.ends(d.run["tasks"]["b"]["agent"], world.push_pr(call, held="r"))
    world.clock.t += 1
    d.tick()
    assert d.run["tasks"]["b"]["held"] == "r" and "triage" not in world.runner.roles()


@pytest.mark.fake_only
def test_a_merge_the_host_is_out_of_reach_to_withdraw_is_withdrawn_later_and_the_run_waits_for_it(world, monkeypatch):
    d = merging(world, monkeypatch)
    commit_aside(d.worktree("a"), "after the merge was asked")
    push_head(d.worktree("a"))
    world.fake.outage("pr_cancel_merge")
    d.tick()
    d.store.update_control(lambda c: c.update(stop=True))
    tick_apart(world, d, 2)
    assert world.final(d) == {"a": "user"} and world.requested() == [1] and not d.run["finished"]
    world.fake.restore()
    assert d.tick()
    assert world.requested() == []


def test_a_merge_that_lands_before_it_can_be_withdrawn_is_reported_for_the_user_to_check(world, monkeypatch):
    d = merging(world, monkeypatch)
    commit_aside(d.worktree("a"), "after the merge was asked")
    push_head(d.worktree("a"))
    world.fake.outage("pr_cancel_merge")
    d.tick()
    world.fake.settle()
    world.fake.restore()
    d.tick()
    said = [(n["text"], n["blocking"]) for n in d.run["notices"] if n["text"].startswith("PR #1:")]
    assert said[-1] == ("PR #1: it merged before its merge could be withdrawn: check what landed", True)


def test_stopping_a_run_keeps_the_merge_the_host_holds(world, monkeypatch):
    d = merging(world, monkeypatch)
    d.store.update_control(lambda c: c.update(stop=True))
    assert d.tick()
    assert world.requested() == [1]


@pytest.mark.fake_only
def test_resuming_a_died_pick_leaves_the_worktree_of_the_run_that_took_the_task(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = lambda call: "RUNNING"  # just started: its worktree is detached, with nothing in it
    died = world.driver()
    other = world.driver(run="other")
    other.tick()
    died.run["picking"] = "a"  # picked at once with the other, which took it meanwhile
    died.save()
    wt = other.run["tasks"]["a"]["worktree"]
    again = world.make_driver()
    again.resume()
    assert B.path(wt).is_dir()


@pytest.mark.parametrize("work", ["on a branch", "uncommitted files", "a commit of its own"])
def test_resuming_a_died_pick_keeps_a_worktree_with_work_in_it(world, work):
    world.plan(("a",))
    d = world.driver()
    wt = d.worktree("a")
    d.vcs.worktree_add(wt, "origin/main")
    if work == "on a branch":
        vcs(wt).switch_create("a", "HEAD")
    elif work == "uncommitted files":
        (B.path(wt) / "notes.txt").write_text("mine\n")
    else:
        commit_aside(wt, "mine")
    d.run["picking"] = "a"
    d.save()
    world.make_driver().resume()
    assert B.path(wt).is_dir()


# --- taking back what a run dropped --------------------------------------------------------------


def drops_claimed(world, slug, leave="half done\n"):
    """A worker that claims as its run does, branches, leaves `leave` uncommitted and stops."""
    def worker(call):
        claim_on_main(world, slug, f"{so.socket.gethostname()}:r")
        branch_off_main(call.cwd, slug)
        if leave:
            (world.at(call.cwd) / "draft.txt").write_text(leave)
        return "stopped=needs re-planning: it overlaps a"
    return worker


def dropped_claimed(world, leave="half done\n", plan=(("c",),)):
    """Run r, which dropped task c, claimed, with no PR."""
    world.plan(*plan)
    world.runner.behaviours["worker"] = [drops_claimed(world, "c", leave)]
    d = world.driver(RUN_R, slugs=["c"])
    world.until_blocked(d)
    assert world.final(d) == {"c": "dropped"}
    return d


def takes_back(world, seen):
    """A worker of a task claimed already: notes where it starts and builds."""
    def worker(call):
        slug = call.prompt.split("Task ", 1)[1].split(",", 1)[0]
        seen.update(branch=vcs(call.cwd).symbolic_ref("HEAD"), head=sha(call.cwd), prompt=call.prompt)
        vcs(call.cwd).fetch("origin")
        if not vcs(call.cwd).merge_base_is_ancestor("refs/remotes/origin/main", "HEAD"):
            world.backend.merge(vcs(call.cwd), "refs/remotes/origin/main", "Merge origin/main")
        return world.push_pr(call)
    return worker


def refusal(world, monkeypatch, *args):
    with pytest.raises(SystemExit) as e:
        orchestrate_add(world, monkeypatch, *args)
    return str(e.value)


def test_an_add_of_a_dropped_claimed_task_says_what_force_would_take_and_override_and_changes_nothing(world, monkeypatch, capsys):
    d = dropped_claimed(world)
    assert "`sdd orchestrate add c --run r` shows what taking it back would do; `sdd release c` re-plans it" in world.pings.sent[0]
    head = sha(world.repo, "refs/heads/c")
    text = refusal(world, monkeypatch, "c")
    assert f"resumes branch c at {head[:12]}: 1 commit origin/main lacks, 1 WIP; local only" in text
    assert "overrides: the drop by run r on " in text and "(worker stopped: needs re-planning: it overlaps a)" in text
    assert f"the claim on main (2026-12-09T10:00:00+01:00 dev@example.com a1b2c3 run={so.socket.gethostname()}:r)" in text
    assert "with --force: `sdd orchestrate add --run r c --force`; a session shows the user" in text and "`sdd release c`" in text
    assert d.store.control() == {} and sha(world.repo, "refs/heads/c") == head

    with pytest.raises(SystemExit, match="it takes --force") as e:
        start_detached(world, monkeypatch, "c", "--run", "other")
    assert "with --force: `sdd orchestrate start --detach --ui-port 0 c --run other --force`" in str(e.value)
    assert world.backend.runs(os.path.join(world.backend.root, "repo/.git/sdd-orchestrate")).names() == ["r"]


@pytest.mark.parametrize("taker", ["the run that dropped it", "another going run", "a new run"])
def test_a_forced_take_resumes_a_dropped_claimed_task_without_a_release(world, monkeypatch, capsys, taker):
    d = dropped_claimed(world, plan=(("c",), ("x",)))
    head = sha(world.repo, "refs/heads/c")
    seen = {}
    world.runner.behaviours["worker"] = takes_back(world, seen)
    if taker == "a new run":
        start_detached(world, monkeypatch, "c", "--run", "new", "--force", "--merge", "all")
        d = world.make_driver("repo/.git/sdd-orchestrate/new")
        d.resume()
    else:
        if taker == "another going run":
            world.runner.behaviours["worker"] = world.runs_on
            d = world.driver("repo/.git/sdd-orchestrate/other", slugs=["x"], concurrency=2)
            d.tick()
            world.runner.behaviours["worker"] = takes_back(world, seen)
        monkeypatch.setattr(sys, "argv", ["sdd-orchestrate", "add", "--run", d.name, "c", "--force"])
        cli.main()
    assert f"takes over: resumes branch c at {head[:12]}" in capsys.readouterr().out
    d.tick()
    assert (seen["branch"], seen["head"]) == ("c", head)
    assert "The task is already claimed by this run: don't claim it again." in seen["prompt"]
    assert "That attempt ended (dropped): worker stopped: needs re-planning: it overlaps a" in seen["prompt"]
    assert [e["reason"] for e in d.run["tasks"]["c"]["earlier"]] == ["worker stopped: needs re-planning: it overlaps a"]
    assert any(t.startswith("c: forced by you over the drop (worker stopped") and t.endswith(f"resuming branch c at {head[:12]}") for t in texts(d))
    tick_until_merged(world, d, "c")
    assert not remote_ref(world, "refs/sdd/owner/c")


@pytest.mark.parametrize("change", ["head", "claim", "pr"])
def test_a_force_is_refused_when_what_it_printed_changed_before_the_drivers_pass(world, monkeypatch, change):
    d = dropped_claimed(world)
    orchestrate_add(world, monkeypatch, "c", "--force")
    if change == "head":
        pushed_branch(world, "c", "someone else's")
        vcs(world.repo).branch_delete("c")
    elif change == "claim":
        def reclaim(p):
            path = p / "docs/tasks/in-progress/c.md"
            path.write_text(path.read_text().replace("a1b2c3", "ffffff"))
        world.on_main(reclaim, "claim c again")
    else:
        world.host.found["c"] = [7]
    d.tick()
    said = {"head": "c: not forced, the head to resume changed", "claim": "c: not forced, its claim changed", "pr": "c: not forced, it has an open PR now (#7)"}
    assert any(t.startswith(said[change]) for t in texts(d)) and world.runner.roles() == ["worker"]
    assert world.final(d) == {"c": "dropped"} and not remote_ref(world, "refs/sdd/owner/c")


def edited_worktree(world, d):
    """The user's checkout of c's branch at the task's path, with an uncommitted file."""
    wt = d.worktree("c")
    if not world.at(wt).is_dir():
        vcs(world.repo).worktree_add(wt, branch="c")
    (world.at(wt) / "edit.txt").write_text("mine\n")
    return wt


def test_a_force_is_refused_when_its_worktree_was_edited_before_the_drivers_pass(world, monkeypatch):
    d = dropped_claimed(world)
    head = sha(world.repo, "refs/heads/c")
    orchestrate_add(world, monkeypatch, "c", "--force")
    wt = edited_worktree(world, d)
    d.tick()
    assert any(t.startswith(f"c: not forced, the uncommitted work in {wt} changed") for t in texts(d))
    assert sha(world.repo, "refs/heads/c") == head and world.runner.roles() == ["worker"]


@pytest.mark.parametrize("args", [(), ("--from", "local")], ids=["as it stands", "from local"])
def test_a_forced_take_the_host_cut_short_after_its_wip_commit_is_tried_again(world, monkeypatch, args):
    d = dropped_claimed(world)
    if args:
        pushed_branch(world, "c", "diverged")
    edited_worktree(world, d)
    orchestrate_add(world, monkeypatch, "c", "--force", *args)
    lines, seen = d.resume_lines, {}

    def out_of_reach(*a):
        monkeypatch.setattr(d, "resume_lines", lines)
        raise so.Unreachable(["gh"], "Could not resolve host: api.github.com")

    monkeypatch.setattr(d, "resume_lines", out_of_reach)
    world.runner.behaviours["worker"] = takes_back(world, seen)
    tick_apart(world, d, 2)
    assert not [t for t in texts(d) if "not forced" in t]
    assert seen["branch"] == "c" and shown(world.repo, seen["head"], "edit.txt") == "mine"


def test_from_local_resumes_work_that_is_only_uncommitted(world, monkeypatch):
    d = dropped_claimed(world, leave="")
    vcs(world.repo).branch_force("c", "refs/remotes/origin/main")
    edited_worktree(world, d)
    seen = {}
    world.runner.behaviours["worker"] = takes_back(world, seen)
    orchestrate_add(world, monkeypatch, "c", "--force", "--from", "local")
    d.tick()
    assert shown(world.repo, seen["head"], "edit.txt") == "mine"


def test_from_a_ref_is_refused_for_a_task_and_a_target_together(world, monkeypatch):
    world.plan(("a",), ("b",))
    with pytest.raises(SystemExit, match="--from some-ref is one task's"):
        start_detached(world, monkeypatch, "a", "--target", "b", "--from", "some-ref")


@pytest.mark.parametrize("holder, said", [
    ("a going run", "c belongs to run first, which is going"),
    ("another machine's run", "as it is claimed by run far on elsewhere, which this machine can't check"),
    ("a session", "as it is claimed outside a run"),
    ("a run with no state", "as it is claimed by run gone, which has no state on this machine"),
    ("a later claim of a run here", "as it was claimed again since the drop, by run first"),
    ("a lock", "as it is locked by run far on elsewhere"),
])
def test_force_doesnt_take_what_someone_else_has(world, monkeypatch, holder, said):
    d = dropped_claimed(world)
    host = so.socket.gethostname()
    by = {"another machine's run": "elsewhere:far", "a session": None, "a run with no state": f"{host}:gone", "a later claim of a run here": f"{host}:first"}

    def reclaim(p):
        path = p / "docs/tasks/in-progress/c.md"
        stamp = "2026-12-10T10:00:00+01:00 dev@example.com ffffff" + (f" run={by[holder]}" if by[holder] else "")
        path.write_text(path.read_text().replace(next(line for line in path.read_text().splitlines() if line.startswith("claimed:")), f"claimed: {stamp}"))

    if holder == "a lock":
        lock_from(world, "c", "elsewhere:far")
    elif holder == "a going run":
        world.store("repo/.git/sdd-orchestrate/first").write(
            "run.json", {"pid": os.getpid(), "finished": None, "tasks": {"c": {"pr": None, "final": None, "started": world.clock.t + 1}}})
    else:
        if holder == "a later claim of a run here":
            world.store("repo/.git/sdd-orchestrate/first").write("run.json", {"finished": True, "tasks": {}})
        world.on_main(reclaim, "claim c again")
    text = refusal(world, monkeypatch, "c", "--force")
    assert said in text and d.store.control() == {}


def test_force_keeps_what_makes_a_resume_wait_and_from_settles_diverged_heads(world, monkeypatch, capsys):
    d = dropped_claimed(world)
    local = sha(world.repo, "refs/heads/c")
    pushed = pushed_branch(world, "c", "diverged")
    assert "c waits for you: its branch c diverged" in refusal(world, monkeypatch, "c", "--force")
    seen = {}
    world.runner.behaviours["worker"] = takes_back(world, seen)
    orchestrate_add(world, monkeypatch, "c", "--force", "--from", "local")
    out = capsys.readouterr().out
    assert f"resumes branch c at {local[:12]} (--from local)" in out and f"{pushed[:12]} is archived" in out and "deleted on origin" in out
    d.tick()
    assert seen["head"] == local
    assert pushed in [sha(world.remote, name) for name, _ in vcs(world.remote).for_each_ref("refs/sdd/attempts/c/")]
    world.drive(d)
    assert world.final(d) == {"c": "merged"}


@pytest.mark.parametrize("flag", ["--fresh", "--from"])
def test_a_forced_take_starts_from_main_or_from_the_ref_the_user_names(world, monkeypatch, capsys, flag):
    d = dropped_claimed(world)
    head = sha(world.repo, "refs/heads/c")
    if flag == "--from":
        vcs(world.repo).branch_force("c-dropped", head)
        vcs(world.repo).branch_delete("c")
    seen = {}
    world.runner.behaviours["worker"] = takes_back(world, seen)
    orchestrate_add(world, monkeypatch, "c", "--force", *(["--fresh"] if flag == "--fresh" else ["--from", "c-dropped"]))
    assert ("starts from origin/main (--fresh)" if flag == "--fresh" else f"resumes branch c at {head[:12]} (--from c-dropped)") in capsys.readouterr().out
    d.tick()
    assert seen["branch"] == "c"
    assert sha(world.repo, "refs/sdd/attempts/c/1") == head
    if flag == "--fresh":
        assert seen["head"] == sha(world.remote, "refs/heads/main") and "don't build on an earlier attempt" in seen["prompt"]
    else:
        assert seen["head"] == head


def test_an_ended_run_started_again_leaves_out_what_it_dropped_and_names_the_add_that_shows_the_force(world, monkeypatch, capsys):
    d = dropped_claimed(world)
    d.store.update_control(lambda c: c.update(stop=True))
    assert d.tick()
    start_detached(world, monkeypatch, "--run", "r")
    d = world.make_driver(RUN_R)
    d.resume()
    assert "c: dropped by this run and still claimed, so left out: `sdd orchestrate add c --run r` shows what forcing it would do" in texts(d)
    world.until_blocked(d)
    assert world.runner.roles() == ["worker"]
    assert "it takes --force" in refusal(world, monkeypatch, "c")


@pytest.mark.parametrize("command", ["add", "start"])
def test_a_force_after_the_run_was_started_again_resumes_with_what_the_earlier_start_recorded(world, monkeypatch, command):
    d = dropped_claimed(world)
    d.store.update_control(lambda c: c.update(stop=True))
    assert d.tick()
    seen = {}
    world.runner.behaviours["worker"] = takes_back(world, seen)
    start_detached(world, monkeypatch, "--run", "r", *(["c", "--force"] if command == "start" else []))
    d = world.make_driver(RUN_R)
    d.resume()
    if command == "add":
        orchestrate_add(world, monkeypatch, "c", "--force")
    world.clock.t += 1
    d.tick()
    assert "That attempt ended (dropped): worker stopped: needs re-planning" in seen["prompt"]
    assert [e["state"] for e in d.run["tasks"]["c"]["earlier"]] == ["dropped"]


@pytest.mark.parametrize("flag", [["--fresh"], ["--from", "remote"]])
def test_fresh_and_from_never_touch_the_branch_of_an_open_pr(world, monkeypatch, flag):
    world.plan(("c",))
    head = pushed_branch(world, "c", "earlier work")
    world.host.found["c"] = [7]
    with pytest.raises(SystemExit, match="c: it has an open PR"):
        start_detached(world, monkeypatch, "c", "--run", "r", *flag)

    del world.host.found["c"]
    start_detached(world, monkeypatch, "c", "--run", "r", *flag)
    world.host.found["c"] = [7]  # opened between the command and the pick
    d = world.make_driver(RUN_R)
    d.resume()
    d.tick()
    assert any(t.startswith("c: skipped, it has an open PR (#7)") for t in texts(d))
    assert remote_ref(world, "refs/heads/c") == head and world.runner.roles() == []


def test_an_add_sets_the_start_of_a_task_in_the_run_that_waits_on_diverged_heads(world, monkeypatch):
    world.plan(("c",))
    pushed_branch(world, "c", "pushed")
    vcs(world.repo).branch_force("c", "refs/remotes/origin/main")
    wt = str(world.repo) + "-local"
    vcs(world.repo).worktree_add(wt, branch="c")
    commit_aside(wt, "local")
    local = sha(wt)
    vcs(world.repo).worktree_remove(wt, force=True)
    seen = {}
    world.runner.behaviours["worker"] = lambda call: seen.update(head=sha(call.cwd)) or "RUNNING"
    d = world.driver(RUN_R, slugs=["c"])
    world.until_blocked(d)
    assert "c" in d.run["obstructed"]

    orchestrate_add(world, monkeypatch, "c", "--from", "local")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert seen["head"] == local and "the start you chose is set for c" in texts(d)


@pytest.mark.parametrize("command", ["add", "start"])
def test_a_from_that_names_nothing_to_resume_fails_the_command(world, monkeypatch, command):
    world.plan(("c",), ("x",))
    world.driver(RUN_R, slugs=["x"])
    with pytest.raises(SystemExit, match="c: --from nope has no commits main lacks to resume"):
        if command == "add":
            orchestrate_add(world, monkeypatch, "c", "--from", "nope")
        else:
            start_detached(world, monkeypatch, "c", "--run", "other", "--from", "nope")


def test_a_from_that_stops_naming_anything_is_told_once(world, monkeypatch):
    world.plan(("c",))
    head = pushed_branch(world, "c", "earlier work")
    vcs(world.repo).fetch("origin")
    vcs(world.repo).branch_force("c-dropped", head)
    start_detached(world, monkeypatch, "c", "--run", "r", "--from", "c-dropped")
    vcs(world.repo).branch_delete("c-dropped")
    d = world.make_driver(RUN_R)
    d.resume()
    for _ in range(4):
        d.tick()
        world.clock.t += so.REFRESH_SECONDS + 1
    assert len([t for t in texts(d) if t.startswith("c: waits for you: --from c-dropped")]) == 1


def test_fresh_on_a_task_the_run_is_working_on_fails_the_command(world, monkeypatch):
    world.plan(("c",))
    world.runner.behaviours["worker"] = world.runs_on
    world.driver(RUN_R, slugs=["c"]).tick()
    with pytest.raises(SystemExit, match="c: this run is working on it"):
        orchestrate_add(world, monkeypatch, "c", "--fresh")


@pytest.mark.parametrize("flag", [["--fresh"], ["--from", "local"]])
def test_start_with_fresh_or_from_and_no_task_named_fails(world, monkeypatch, flag):
    world.plan(("c",))
    with pytest.raises(SystemExit, match="name the tasks or targets"):
        start_detached(world, monkeypatch, *flag)


def test_a_newer_force_replaces_one_still_waiting_for_a_slot(world, monkeypatch):
    d = dropped_claimed(world, plan=(("c",), ("x",)))
    world.runner.behaviours["worker"] = world.runs_on
    orchestrate_add(world, monkeypatch, "x")
    world.clock.t += 1
    d.tick()
    orchestrate_add(world, monkeypatch, "c", "--force")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    orchestrate_add(world, monkeypatch, "c", "--force", "--fresh")
    world.clock.t += so.REFRESH_SECONDS + 1
    d.tick()
    assert d.run["forced"]["c"]["choice"] == {"fresh": True}


def test_a_task_dropped_before_its_claim_is_taken_again_once_its_file_changes_on_main(world):
    world.plan(("a",))
    world.runner.behaviours["worker"] = [lambda call: "Done!", lambda call: "Done!", world.open_pr]
    d = world.until_blocked(world.driver())

    def redefine(p):
        path = p / "docs/tasks/todo/a.md"
        path.write_text(path.read_text() + "\nmore detail\n")

    world.on_main(redefine, "redefine a")
    world.clock.t += so.REFRESH_SECONDS + 1
    world.drive(d)
    assert world.final(d) == {"a": "merged"}
    assert [e["state"] for e in d.run["tasks"]["a"]["earlier"]] == ["dropped"]


def test_a_forced_take_of_a_task_with_nothing_kept_and_of_the_one_behind_it_needs_no_outside_prereqs_flag(world, monkeypatch, capsys):
    d = dropped_claimed(world, leave=None, plan=(("c",), ("b", "--after", "c")))
    seen = {}
    world.runner.behaviours["worker"] = [takes_back(world, seen), world.open_pr]
    orchestrate_add(world, monkeypatch, "b", "c", "--force")
    assert "takes over: nothing was kept: it starts from origin/main" in capsys.readouterr().out
    world.clock.t += 1
    world.drive(d)
    assert seen["branch"] == "c" and "An earlier attempt left nothing on its branch" in seen["prompt"]
    assert "That attempt ended (dropped)" in seen["prompt"] and world.final(d) == {"c": "merged", "b": "merged"}


@pytest.mark.parametrize("flag", ["--fresh", "--from"])
def test_fresh_and_from_name_the_start_of_a_task_not_claimed(world, monkeypatch, flag):
    world.plan(("c",))
    head = pushed_branch(world, "c", "earlier work")
    seen = {}

    def worker(call):
        seen.update(head=sha(call.cwd))
        claim_on_main(world, "c")
        if flag == "--fresh":
            branch_off_main(call.cwd, "c")
        else:
            vcs(call.cwd).fetch("origin")
            world.backend.merge(vcs(call.cwd), "refs/remotes/origin/main", "Merge origin/main")
        return world.push_pr(call)

    world.runner.behaviours["worker"] = worker
    start_detached(world, monkeypatch, "c", "--run", "r", "--merge", "all", flag, *(["remote"] if flag == "--from" else []))
    d = world.make_driver(RUN_R)
    d.resume()
    world.drive(d)
    assert seen["head"] == (head if flag == "--from" else sha(world.remote, "refs/heads/main~2"))
    assert sha(world.repo, "refs/sdd/attempts/c/1") == head == remote_ref(world, "refs/sdd/attempts/c/1")
    assert world.final(d) == {"c": "merged"}
