"""Deterministic simulation of `sdd orchestrate` (adr: 2026-12-17-ports-and-dst-for-sdd-testing): a seeded PRNG plays the
agents, the other sessions, the host, the network and the driver's own death, and the run's invariants are checked after
every step. A run is chaos for a while, then calm: faults stop and agents succeed, and it must end or block.

`pytest -k test_dst --dst-seed=<N>` replays a seed; `--dst-seeds=<N>` or `DST_SEEDS=<N>` sets how many run.

Agents outlive the driver that started them. Not modelled: other runs on the repo, `stop`, `add` and an ended run started
again are left to `test_orchestrate.py`.
"""
import contextlib
import json
import os
import random
import re
import types
import uuid

import pytest

import fakes
import test_orchestrate as scenarios
from conftest import Backend
from sdd import orchestrate as so
from sdd.errors import Error
from sdd.ops.review import MARKER_LINE_RE

# Measured 2026-12-18: a seed takes 0.07 to 0.2s, so these add 1 to 2s to a default run.
DEFAULT_SEEDS = 12
CHAOS_STEPS = (30, 90)
CALM_PASSES = 80
AGENTS_PER_TASK = 40  # past this a run is taken as dispatching without end
RISKS = ("low", "medium", "high", "critical")
MUTATING = ("fetch", "push", "worktree_add", "worktree_remove", "branch_delete", "branch_force", "commit_all", "copy_file", "reset_hard",
            "merge_ff_only", "switch_create", "update_ref", "delete_remote_branch")
NETWORK_VERBS = ("fetch", "push", "ls_remote")
HOST_VERBS = ("pr_find", "pr_create", "pr_state", "pr_merge", "pr_cancel_merge", "pr_ready", "pr_approve", "comment_list", "comment_get")


class Violation(AssertionError):
    pass


class Crash(BaseException):
    """The driver's process dying: not an `Exception`, so nothing in the driver catches it."""


def check(ok, what):
    if not ok:
        raise Violation(what)


class SimRunner:
    """Agents that run until the simulation ends them; `stalled` ones never do."""

    def __init__(self, sim):
        self.sim, self.running, self.count = sim, {}, 0
        self.behaviours = {}

    def start(self, prompt, cwd, log, model=None, session=None, resume=None):
        self.count += 1
        pid = 100_000 + self.count
        role = scenarios.role_of(prompt)
        # A final fix resumes its worker's session, so its prompt names no task: its worktree does.
        named = re.search(r"[Tt]ask ([a-z0-9-]+)", prompt)
        slug = named.group(1) if named else os.path.basename(cwd)
        stalled = self.sim.chaos and self.sim.rng.random() < 0.07
        self.running[pid] = types.SimpleNamespace(pid=pid, role=role, slug=slug, prompt=prompt, cwd=cwd, log=log, stalled=stalled,
                                                  session=session or resume, started=self.sim.clock.t)
        self.sim.log(f"start {role} {slug} pid={pid}{' (will stall)' if stalled else ''}")
        self.sim.check_start(pid)
        log_path = re.search(r"its output is in (\S+\.log)", prompt)
        if role == "triage" and log_path:  # what failed, for the trace
            store = self.sim.backend.store(os.path.dirname(os.path.dirname(log_path[1])))
            self.sim.log(f"triage of: {store.read_text('agents/' + os.path.basename(log_path[1]))}"[:600])
        self.sim.hit()
        return pid

    def find(self, session):
        return next((a.pid for a in self.running.values() if a.session == session), None)

    def alive(self, pid):
        return pid in self.running

    def busy(self, pid):
        return False

    def stop(self, pid):
        agent = self.running.pop(pid, None)
        if agent:
            self.sim.log(f"driver stops {agent.role} pid={pid}")
            self.sim.bad(agent.slug, "stopped by the driver")
            if pid == self.sim.trying and agent.stalled:
                self.sim.wait_until, self.sim.trying = None, None

    def result(self, log):
        return so.final_result(self.sim.backend.read_log(log))

    def usage_limit(self, log):
        return so.usage_limit(self.sim.backend.read_log(log))


class VcsProxy:
    """The driver's git: a crash may come before or after anything it changes."""

    def __init__(self, inner, sim):
        self._inner, self._sim = inner, sim

    def for_path(self, path):
        return VcsProxy(self._inner.for_path(path), self._sim)

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if name not in MUTATING:
            return value

        def call(*args, **kwargs):
            self._sim.hit()
            result = value(*args, **kwargs)
            if name == "delete_remote_branch":  # GitHub closes the branch's PR at once
                self._sim.world.fake.pr_find_quietly(args[1])
            self._sim.hit()
            return result
        return call


class HostProxy:
    """The driver's host: crashes, an odd reply now and then, and the merges checked as they are asked."""

    def __init__(self, sim):
        self._sim = sim

    def __getattr__(self, name):
        value = getattr(self._sim.world.host, name)

        def call(*args):
            sim = self._sim
            sim.hit()
            slug = sim.world.fake.prs[int(scenarios.number(args[0]))]["head"] if name == sim.spurious else None
            if slug in sim.tasks:  # not a ship PR, whose failure would be another task's
                sim.spurious = None
                sim.log(f"odd reply to {name} of {slug}")
                sim.odd.add(slug)
                raise Error("gh: unexpected reply")
            if name == "pr_merge":
                sim.check_merge_request(int(scenarios.number(args[0])), args[1] if len(args) > 1 else None)
            result = value(*args)
            sim.hit()
            return result
        return call


class SimStore(fakes.MemoryStore):
    def __init__(self, registry, path, sim):
        super().__init__(registry, path)
        self.sim = sim

    def write(self, name, data):
        if name != "run.json":
            return super().write(name, data)
        self.sim.hit()
        before = self.read(name)
        super().write(name, data)
        if before and before["started"] == data["started"]:
            self.sim.check_saved(before, self.read(name))
        self.sim.hit()


class SimHarness:
    def __init__(self, seed, monkeypatch):
        self.seed, self.rng = seed, random.Random(seed)
        ids = random.Random(seed + 1)
        monkeypatch.setattr(so, "uuid", types.SimpleNamespace(uuid4=lambda: uuid.UUID(int=ids.getrandbits(128))))
        monkeypatch.setenv("SDD_RETRY_SECONDS", "0,0")
        self.backend = Backend("fake", "/sim")
        monkeypatch.setattr(scenarios, "B", self.backend)
        self.trace, self.step = [], 0
        self.chaos, self.countdown, self.spurious = True, None, None
        self.fails, self.odd, self.moved, self.pushed, self.ci, self.other_claims, self.unreachables = {}, set(), set(), set(), set(), set(), {}
        self.hand_merged, self.released = set(), set()
        self.limit_until, self.resets_at = 0, None  # the account's usage limit: agents that end before it lifts end on it
        self.wait_until, self.trying = None, None  # until when the run may start no agent, then the one agent that tries the limit
        self.requested = {}  # PR -> the head the driver asked to merge
        self.tasks = {}  # slug -> what was planned
        self.runner = SimRunner(self)
        self.world = scenarios.World(self.backend, clock=scenarios.Clock(), runner=self.runner)
        self.clock = self.world.clock
        self.serial = 0

    # --- bookkeeping ---

    def log(self, text):
        self.trace.append(f"{self.step:3} {text}")

    def hit(self):
        """A point the driver may die at."""
        if self.countdown is not None:
            self.countdown -= 1
            if self.countdown < 0:
                self.countdown = None
                raise Crash

    def bad(self, slug, what):
        self.fails.setdefault(slug, []).append(what)

    def next(self):
        self.serial += 1
        return self.serial

    @contextlib.contextmanager
    def calm_world(self):
        """Everyone but the driver reaches the remote and the host: agents, other sessions and the checks."""
        git, host = self.backend.world, self.world.fake
        saved = git.outages, host.outages
        git.outages, host.outages = {}, {}
        try:
            yield
        finally:
            git.outages, host.outages = saved

    def faulty(self):
        return bool(self.backend.world.outages or self.world.fake.outages)

    # --- the run ---

    def plan(self):
        rng = self.rng
        slugs = [f"t{i}" for i in range(rng.randint(2, 5))]
        rows = []
        for i, slug in enumerate(slugs):
            after = [p for p in slugs[:i] if rng.random() < 0.3]
            areas = rng.choice(([], ["web"], ["web/forms"], ["api"]))
            meta = {"after": after, "areas": areas, "needs": rng.random() < 0.08, "user_review": rng.random() < 0.12}
            self.tasks[slug] = meta
            extra = (["--after", *after] if after else []) + (["--areas", *areas] if areas else [])
            extra += (["--needs", "user"] if meta["needs"] else []) + (["--user-review", "look at it"] if meta["user_review"] else [])
            rows.append((slug, *extra))
        self.world.plan(*rows)
        sinks = [s for s in slugs if not any(s in m["after"] for m in self.tasks.values())]
        self.settings = {"targets": sinks if rng.random() < 0.25 else [], "slugs": [], "concurrency": rng.randint(1, 3),
                         "merge": rng.choice(("none", "low", "medium", "high", "all", "all", "all")), "approve": True, "budget": None,
                         "replan_limit": 3, "models": dict(so.DEFAULT_MODELS), "review_areas": ["web"] if rng.random() < 0.25 else []}
        self.log(f"plan {self.tasks} merge={self.settings['merge']} concurrency={self.settings['concurrency']} "
                 f"targets={self.settings['targets']} review_areas={self.settings['review_areas']}")

    def make_driver(self):
        store = SimStore(self.backend.registry, os.path.join(self.backend.root, "state"), self)
        return so.Driver(str(self.world.repo), store, runner=self.runner, notifier=self.world.pings, clock=self.clock, sleep=self.world.sleep,
                         vcs=VcsProxy(scenarios.vcs(self.world.repo), self), host=HostProxy(self))

    def run(self):
        try:
            self.plan()
            self.driver = self.make_driver()
            self.driver.start(dict(self.settings), outside_ok=True)
            for self.step in range(1, self.rng.randint(*CHAOS_STEPS)):
                if self.finished():
                    break
                self.chaos_step()
                self.check_all()
            self.settle_down()
            self.check_end()
        except Exception as e:
            kind = Violation if isinstance(e, Violation) else AssertionError
            notices = [n["text"] for n in (self.saved() or {}).get("notices", [])[-12:]]
            raise kind(f"seed {self.seed} failed (replay: --dst-seed={self.seed}): {type(e).__name__}: {e}\n" + "\n".join(self.trace[-80:])
                       + "\nnotices:\n" + "\n".join(notices)) from e

    def saved(self):
        return self.backend.store(os.path.join(self.backend.root, "state")).read("run.json")

    def finished(self):
        return bool((self.saved() or {}).get("finished"))

    def tick(self):
        try:
            self.driver.tick()
        except Crash:
            self.log("the driver dies")
            del self.driver
            if not self.saved()["finished"]:
                self.driver = self.make_driver()
                self.driver.resume()
        else:
            self.countdown = None
            if not self.faulty() and not self.finished():
                self.check_queued()

    def chaos_step(self):
        events = [(30, self.tick), (22, self.end_an_agent), (8, self.advance_clock), (3, self.commit_on_main), (3, self.conflict_on_main),
                  (4, self.push_to_a_pr), (2, self.merge_by_hand), (3, self.fail_ci), (3, self.pass_ci), (3, self.land_queued),
                  (5, self.answer), (3, self.release), (1, self.release_in_flight), (3, self.other_session), (4, self.outage),
                  (5, self.restore), (5, self.arm_crash), (2, self.arm_odd_reply), (2, self.usage_limit)]
        event = self.rng.choices([e for _, e in events], [w for w, _ in events])[0]
        if event == self.tick:
            self.log("tick")
            self.tick()
        else:
            event()

    def advance_clock(self):
        seconds = self.rng.choice((1, 10, so.REFRESH_SECONDS + 1, so.REFRESH_SECONDS + 1, so.STALL_SECONDS + 1))
        self.log(f"clock +{seconds}s")
        self.clock.t += seconds

    def arm_crash(self):
        self.countdown = self.rng.randint(0, 30)

    def arm_odd_reply(self):
        self.spurious = self.rng.choice(("pr_state", "comment_list", "pr_merge"))

    def usage_limit(self):
        if self.wait_until is not None:
            return
        self.limit_until = self.clock.t + self.rng.choice((300, 1800, 3 * 3600))
        # A reset is on time, unknown, or late.
        self.resets_at = self.rng.choice((self.limit_until, None, self.clock.t + 60))
        self.log(f"usage limit for {self.limit_until - self.clock.t:.0f}s")

    def outage(self):
        attempts = self.rng.choice((1, 2, 3, -1))
        if self.rng.random() < 0.6:
            verb, target = self.rng.choice(NETWORK_VERBS), self.backend.world
        else:
            verb, target = self.rng.choice(HOST_VERBS), self.world.fake
        self.log(f"outage of {verb}, {attempts} tries")
        target.outage(verb, attempts)

    def restore(self):
        self.backend.world.restore()
        self.world.fake.restore()

    # --- other sessions and the host ---

    def open_prs(self):
        return [p for n, p in sorted(self.world.fake.prs.items()) if p["head"] in self.tasks and p["state"] == "open"]

    def a_pr(self):
        prs = self.open_prs()
        return self.rng.choice(prs) if prs else None

    def commit_on_main(self):
        with self.calm_world():
            n = self.next()
            self.log("commit on main")
            self.world.on_main(lambda p: (p / f"main-{n}.txt").write_text("x\n"), "unrelated")

    def conflict_on_main(self):
        with self.calm_world():
            p = self.a_pr()
            if p:
                n = self.next()
                self.log(f"main now conflicts with {p['head']}")
                self.world.on_main(lambda d: (d / f"{p['head']}.txt").write_text(f"external {n}\n"), "conflicting")

    def push_to_a_pr(self):
        with self.calm_world():
            p = self.a_pr()
            if not p:
                return
            remote = scenarios.vcs(self.world.remote)
            scratch = os.path.join(self.backend.root, "scratch")
            remote.worktree_add(scratch, f"refs/heads/{p['head']}")
            wt = remote.for_path(scratch)
            wt.write_file(f"external-{self.next()}.txt", "x\n")
            wt.commit_all("someone else's commit", ".")
            remote.update_ref(f"refs/heads/{p['head']}", wt.rev_parse("HEAD"))
            remote.worktree_remove(scratch)
            self.pushed.add(p["head"])
            self.log(f"someone pushes to {p['head']}")

    def merge_by_hand(self):
        with self.calm_world():
            p = self.a_pr()
            if p and self.world.fake._state(p) in ("open", "waiting"):
                self.log(f"someone merges {p['head']}")
                self.moved.add(p["head"])
                self.hand_merged.add(p["head"])
                self.requested.pop(p["number"], None)
                self.world.fake.land(p["number"])

    def fail_ci(self):
        p = self.a_pr()
        if p:
            self.log(f"a check fails on {p['head']}")
            self.ci.add(p["head"])
            self.world.fake.check(p["number"], "ci", "failure")

    def pass_ci(self):
        for p in self.open_prs():
            p["checks"].clear()

    def land_queued(self):
        with self.calm_world():
            for p in self.open_prs():
                p["held"] = False
            landed = self.world.fake.settle()
            for number in landed:
                self.log(f"the host lands queued PR #{number}")

    def open_questions(self):
        with self.calm_world():
            main = scenarios.vcs(self.world.remote)
            found = {state: [os.path.basename(f) for f in main.list_files(f"docs/questions/{state}/", rev="refs/heads/main") if f.endswith(".md")]
                     for state in ("open", "answered")}
            # A PR that never merged main brings its copy of an answered question back: someone removes it.
            stale = sorted(set(found["open"]) & set(found["answered"]))
            if stale:
                self.log(f"the user removes the stale open copy of {', '.join(stale)}")
                def tidy(p):
                    for name in stale:
                        (p / f"docs/questions/open/{name}").unlink()
                    (p / "docs/questions/open/.gitkeep").write_text("")  # `sdd validate` wants the directory kept
                self.world.on_main(tidy, "drop stale question")
            return [name[:-3] for name in found["open"] if name not in stale]

    def answer(self):
        questions = self.open_questions()
        if questions:
            q = self.rng.choice(sorted(questions))
            self.log(f"the user answers {q}")
            with self.calm_world():
                self.world.on_main(lambda p: scenarios.answer_q(p, q), f"answer {q}")

    def state_on_main(self, slug):
        with self.calm_world():
            files = scenarios.vcs(self.world.remote).list_files("docs/tasks/", rev="refs/heads/main")
        return next(f.split("/")[2] for f in files if os.path.basename(f) == f"{slug}.md")

    def move_on_main(self, slug, to):
        def move(p):
            source = next((p / "docs/tasks").glob(f"*/{slug}.md"), None) or next((p / "docs/tasks").glob(f"done/*/{slug}.md"))
            source.rename(p / f"docs/tasks/{to}/{slug}.md")
        with self.calm_world():
            self.world.on_main(move, f"{to} {slug}")

    def release(self):
        """The user releases a task the run let go, to have it taken again."""
        tasks = (self.saved() or {}).get("tasks", {})
        stuck = sorted(s for s, t in tasks.items() if t["final"] and t["final"]["state"] in ("dropped", "user") and self.state_on_main(s) == "in-progress")
        if stuck:
            slug = self.rng.choice(stuck)
            self.log(f"the user releases {slug}")
            self.move_on_main(slug, "todo")

    def release_in_flight(self):
        tasks = (self.saved() or {}).get("tasks", {})
        # Only one the driver has seen claimed and isn't merging: a release it couldn't notice is the user's to sort out.
        busy = sorted(s for s, t in tasks.items() if not t["final"] and t["seen_in_progress"] and not t["queued"] and self.state_on_main(s) == "in-progress")
        if busy:
            slug = self.rng.choice(busy)
            self.log(f"the user releases {slug}, in flight")
            self.moved.add(slug)
            self.released.add(slug)
            self.move_on_main(slug, "todo")

    def other_session(self):
        """A claim some other session made is finished or given up."""
        claims = sorted(s for s in self.other_claims if self.state_on_main(s) == "in-progress")
        if claims:
            slug = self.rng.choice(claims)
            to = self.rng.choice(("todo", "done/2026-01-01"))
            self.log(f"the other session moves {slug} to {to}")
            self.other_claims.discard(slug)
            self.moved.add(slug)
            self.move_on_main(slug, to)

    # --- agents ---

    def end_an_agent(self):
        ready = [a for _, a in sorted(self.runner.running.items()) if not a.stalled]
        if not ready:
            return
        agent = self.rng.choice(ready)
        limited = self.clock.t < self.limit_until
        with self.calm_world():
            report = self.cut_short(agent) if limited else self.act(agent)
        self.log(f"{agent.role} {agent.slug} ends{' on the usage limit' if limited else ''}: {report.splitlines()[0] if report else 'nothing'}")
        if limited:
            self.backend.append_log(agent.log, scenarios.log_lines(scenarios.on_limit(self.resets_at, said=report)))
            reset = self.resets_at if self.resets_at and self.resets_at > agent.started else float("inf")
            self.wait_until, self.trying = min(reset, self.clock.t + so.USAGE_LIMIT_RETRY_SECONDS), None
        elif report:
            self.backend.append_log(agent.log, json.dumps({"type": "result", "result": report}) + "\n")
        if not limited and agent.pid == self.trying:
            self.wait_until, self.trying = None, None
        del self.runner.running[agent.pid]

    def cut_short(self, agent):
        """What an agent the usage limit ends had done: nothing, part of its work, or its step, reported or not."""
        done = self.rng.choice(("nothing", "part", "step", "reported"))
        if done == "part" and agent.role in ("worker", "fix"):
            self.work(agent.cwd, agent.slug, push=False)
        if done in ("step", "reported") and agent.role != "triage":
            chaos, self.chaos = self.chaos, False  # its step done well: what else an agent may do has its own outcomes
            try:
                report = self.act(agent)
            finally:
                self.chaos = chaos
            return report if done == "reported" else None
        return None

    def check_start(self, pid):
        """Invariant 6: while the usage limit holds no agent starts, and then one at a time until one gets through it."""
        if self.wait_until is None:
            return
        check(self.clock.t >= self.wait_until, f"an agent started {self.wait_until - self.clock.t:.0f}s before the usage limit is to be tried")
        check(self.trying not in self.runner.running, "an agent started while another tries the usage limit")
        self.trying = pid

    def act(self, agent):
        rng, slug, role = self.rng, agent.slug, agent.role
        if role == "judge":
            if self.chaos and rng.random() < 0.1:
                self.bad(slug, "no report")
                return "I can't say."
            return f"decision=1: {rng.choice(('fix', 'drop'))}: because"
        if role == "triage":
            verdict = rng.choice(("retry", "retry", "drop", "user")) if self.chaos else "retry"
            return f"{verdict}=so it is"
        outcome = "ok"
        if self.chaos:
            outcome = rng.choices(("ok", "stopped", "malformed", "unreachable", "taken", "held"), (70, 6, 6, 8, 4, 6))[0]
        if outcome == "unreachable":
            key = (slug, role)
            if self.unreachables.get(key, 0) < so.UNREACHABLE_REDOS:
                self.unreachables[key] = self.unreachables.get(key, 0) + 1
                return "unreachable=git push: fatal: unable to access the remote: Could not resolve host: example.com"
            outcome = "ok"
        if outcome in ("stopped", "malformed"):
            self.bad(slug, outcome)
            if role in ("worker", "fix") and rng.random() < 0.5:
                self.work(agent.cwd, slug, push=False)
            return "stopped=it gave up" if outcome == "stopped" else "All done, I think."
        if role == "worker":
            return self.worker(agent, slug, outcome)
        number = int(re.search(r"PR (\d+)", agent.prompt).group(1))
        rnd = int(re.search(r"round: (\d+)", agent.prompt).group(1))
        if role in ("review", "rereview"):
            return self.reviewer(slug, number, rnd)
        return self.fixer(agent, slug, number, rnd, outcome)

    def work(self, cwd, slug, push=True, edit=None):
        """An agent's work in its worktree: onto the task's branch, up to date with it and main, a change, a commit, a push.
        Returns the head."""
        v = scenarios.vcs(cwd)
        v.fetch("origin")
        pushed = v.rev_parse(f"refs/remotes/origin/{slug}", check=False)
        if v.symbolic_ref("HEAD") != slug:
            local = v.rev_parse(f"refs/heads/{slug}", check=False)
            start = f"refs/heads/{slug}" if local else f"refs/remotes/origin/{slug}" if pushed else "refs/remotes/origin/main"
            v.switch_create(slug, start, force=bool(local))
        if v.status_porcelain().strip():
            v.commit_all("left by an earlier agent", ".")
        for ref in ([f"refs/remotes/origin/{slug}"] if pushed else []) + ["refs/remotes/origin/main"]:
            if not v.merge_base_is_ancestor(ref, "HEAD"):
                self.merge(v, slug, ref)
        if edit:
            edit(self.world.at(cwd))
        if v.status_porcelain().strip():
            v.commit_all(f"work on {slug}", ".")
        if push:
            v.push("origin", f"HEAD:refs/heads/{slug}")
        return v.rev_parse("HEAD")

    def merge(self, v, slug, ref):
        conflicts = v.merge_tree("HEAD", ref)[1]

        def resolve(wt):
            for path in conflicts:
                if not path.startswith("docs/"):
                    wt.write_file(path, f"resolved for {slug}\n")
            if any(path.startswith("docs/") for path in conflicts):  # a task moved on both sides: main's place for it stands
                theirs = next(f for f in wt.list_files("docs/tasks/", rev=ref) if os.path.basename(f) == f"{slug}.md")
                for f in wt.list_files(os.path.join(wt.toplevel(), "docs/tasks")):
                    if os.path.basename(f) == f"{slug}.md":
                        wt.remove_file(f)
                wt.write_file(theirs, wt.read_file(theirs, rev=ref))
        self.backend.merge(v, ref, f"merge {ref}", resolve)

    def finish_task(self, wt, slug):
        source = wt / f"docs/tasks/in-progress/{slug}.md"
        if source.exists():
            source.rename(wt / f"docs/tasks/done/2026-01-01/{slug}.md")

    def worker(self, agent, slug, outcome):
        claimed_already = "already claimed by this run" in agent.prompt
        state = self.state_on_main(slug)
        if outcome == "taken" and state == "todo" and not claimed_already:
            self.move_on_main(slug, "in-progress")
            self.other_claims.add(slug)
            return "taken=claimed by another session"
        if state == "todo":
            self.move_on_main(slug, "in-progress")
        question = f"q-{slug}-{self.next()}" if outcome == "held" else None

        def build(wt):
            (wt / f"{slug}.txt").write_text(f"{slug} {self.next()}\n")
            self.finish_task(wt, slug)
            if question:
                self.ask(wt, slug, question)
        self.work(agent.cwd, slug, edit=build)
        found = self.world.fake.pr_find_quietly(slug)
        if found:
            number = found[0]
        else:
            try:
                number = int(scenarios.number(self.world.fake.pr_create("main", slug, slug.upper(), "")))
            except Error as e:
                self.bad(slug, "stopped")
                return f"stopped={e}"
            if self.rng.random() < 0.3:
                self.world.fake.hold(number)  # a repo whose merges queue
        return f"pr=https://github.com/o/r/pull/{number}\nchecks={scenarios.sha(agent.cwd)}" + (f"\nheld={question}" if question else "")

    def ask(self, wt, slug, question):
        out = scenarios.sdd("ask", question, "--title", "Which?", "--task", slug, "--blocks", slug, cwd=wt)
        path = self.backend.path(out.strip())
        path.write_text(path.read_text().replace("## Question\n", "## Question\n\nWhich?\n").replace("## Context\n", "## Context\n\nSee it.\n"))

    def reviewer(self, slug, number, rnd):
        findings, risk, areas = "0/0/0/0", "low", ""
        rng = self.rng
        if self.chaos:
            findings = rng.choices(("0/0/0/0", "0/0/0/1", "0/0/1/0", "0/1/0/1", "1/0/0/0"), (55, 18, 17, 7, 3))[0]
            risk = rng.choices(RISKS, (60, 20, 14, 6))[0]
            areas = rng.choice(("", "", "api", "web/forms"))
        head = scenarios.sha(self.world.remote, f"refs/heads/{slug}")
        cid = self.world.comment(number, f"<!-- sdd-review pr={number} round={rnd} commit={head} findings={findings} risk={risk} areas={areas} -->\n\nReview.")
        return f"review={cid}\nrisk={risk} floor=low residual={risk}\nfindings={findings}"

    def fixer(self, agent, slug, number, rnd, outcome):
        question = f"q-{slug}-{self.next()}" if outcome == "held" else None

        def fix(wt):
            (wt / f"{slug}-fix.txt").append_text(f"round {rnd} {self.next()}\n")
            self.finish_task(wt, slug)
            if question:
                self.ask(wt, slug, question)
        head = self.work(agent.cwd, slug, edit=fix)
        report = f"checks={head}" + (f"\nheld={question}" if question else "")
        reviews = [c for c in self.world.comments(number) if c["body"].startswith("<!-- sdd-review")]
        if not reviews:
            return report
        source = " source=prompt" if "A finding that comes in the prompt" in agent.prompt else ""
        unfixed = f" unfixed={self.rng.choice((0, 0, 0, 1)) if self.chaos else 0}" if "The final fix" in agent.prompt else ""
        cid = self.world.comment(number, f"<!-- sdd-decisions pr={number} round={rnd} review={reviews[-1]['id']} commit={head}{source}{unfixed} -->\n\nDone.")
        disputed = "\ndisputed=1: not a problem" if self.chaos and self.rng.random() < 0.1 else ""
        return f"{report}\ndecisions={cid}{disputed}"

    # --- the invariants ---

    def check_merge_request(self, number, head):
        """Invariants 1 and 2, when the driver asks the host to merge."""
        p = self.world.fake.prs.get(number)
        if not p or p["head"] not in self.tasks or p["state"] != "open":
            return
        slug = p["head"]
        check(head == self.backend.world.vcs(str(self.world.remote)).rev_parse(f"refs/heads/{slug}", check=False),
              f"{slug}: asked to merge {head and head[:12]}, not the head of its branch")
        markers = []
        for c in p["comments"]:
            m = MARKER_LINE_RE.match(c["body"].split("\n", 1)[0])
            markers.append((m.group(1), c["id"], dict(kv.split("=", 1) for kv in m.group(2).split())))
        reviews = [m for m in markers if m[0] == "sdd-review"]
        check(reviews, f"{slug}: merged without a review")
        kind, _, fields = markers[-1]
        review = fields if kind == "sdd-review" else next(f for _, cid, f in reviews if str(cid) == fields["review"])
        critical, high, medium, low = map(int, review["findings"].split("/"))
        check(not (critical or high or medium), f"{slug}: merged with findings {review['findings']} and no review of their fix")
        check(not low if kind == "sdd-review" else fields.get("source") != "prompt", f"{slug}: merged with a fix still to make or to review")
        check(fields["commit"] == head, f"{slug}: asked to merge {head[:12]}, past the approved {fields['commit'][:12]}")

        meta, policy, latest = self.tasks[slug], self.settings["merge"], reviews[-1][2]
        check(not meta["user_review"], f"{slug}: merged though marked for the user's review")
        allowed = policy == "all" or (policy != "none" and RISKS.index(latest["risk"]) <= RISKS.index(policy))
        check(allowed, f"{slug}: merged at risk {latest['risk']} under merge={policy}")
        areas = meta["areas"] + [a for _, _, f in reviews for a in f["areas"].split(",") if a]
        for wanted in self.settings["review_areas"]:
            check(not any(a == wanted or a.startswith(wanted + "/") for a in areas), f"{slug}: merged though it touches {wanted}")
        self.requested[number] = head

    def check_queued(self):
        """Invariant 1 for a merge the host holds: once the driver has looked, none waits on a head it didn't ask for."""
        remote = self.backend.world.vcs(str(self.world.remote))
        for p in self.open_prs():
            if p["auto"]:
                head = remote.rev_parse(f"refs/heads/{p['head']}")
                check(self.requested.get(p["number"]) == head,
                      f"{p['head']}: the host still waits to merge it, at {head[:12]}, not the head the driver asked for")

    def check_saved(self, before, after):
        """Invariants 3 and 4, on each save against the one before it, across the driver's deaths."""
        for slug, old in before["tasks"].items():
            new = after["tasks"].get(slug)
            check(new, f"{slug}: its record is gone")
            retaken = len(new.get("earlier", [])) > len(old.get("earlier", []))
            if old["final"]:
                check(new["final"] or retaken, f"{slug}: {old['final']['state']} before, in flight now without being taken again")
                continue
            check(not retaken, f"{slug}: taken again while still in the run")
            check(not old["pr"] or new["pr"] == old["pr"], f"{slug}: forgot its PR #{old['pr']}")
            if old["held"] and not new["held"] and not new["final"]:
                check(old["held"] not in self.open_questions(), f"{slug}: no longer held on {old['held']}, which is still open")
        for slug, t in after["tasks"].items():
            old = before["tasks"].get(slug)
            if t["final"] and not (old and old["final"]):
                self.check_let_go(slug, t)

    def check_let_go(self, slug, t):
        """Nothing but what happened to the task takes it off the run: never the network or the driver's death."""
        state, reason = t["final"]["state"], t["final"]["reason"]
        fails = self.fails.get(slug, [])
        causes = {
            "merged": True,
            "taken": slug in self.other_claims or slug in self.moved,
            "dropped": (reason.startswith("worker stopped") and "stopped" in fails)
                       or (reason.endswith("twice") and len(fails) >= 2)
                       or (reason.startswith("the task was moved out") and slug in self.moved)
                       or (reason.startswith(("triage", "advance failed", "request_merge failed", "check_merge failed")) and slug in self.odd),
            "user": (reason.startswith("approved") and self.tasks[slug]["user_review"])
                    or reason.startswith("approved; risk") or (reason.startswith("approved; touches") and self.settings["review_areas"])
                    or (reason.startswith("the branch moved past") and slug in self.pushed)
                    or (reason.startswith("the host") and (slug in self.pushed | self.odd | self.ci or "conflict" in reason))
                    or (reason.endswith("is merged") and slug in self.hand_merged)
                    or (reason.startswith("triage") and slug in self.odd)
                    or "rounds with findings" in reason,
        }
        check(causes.get(state), f"{slug}: {state} with no cause in what happened to it: {reason}")

    def check_all(self):
        check(self.runner.count <= AGENTS_PER_TASK * len(self.tasks), f"{self.runner.count} agents started: the run doesn't converge")
        busy = [a.slug for a in self.runner.running.values()]
        check(len(busy) == len(set(busy)), f"two agents at once in a task's worktree: {sorted(busy)}")
        merged = [n for n in self.world.fake.landed if self.world.fake.prs[n]["head"] in self.tasks]
        check(len(merged) == len(set(merged)), "a PR landed twice")

    def settle_down(self):
        """Faults stop, agents succeed, the user answers: the run must end, or block on what is left to them."""
        self.chaos, self.countdown, self.spurious, self.limit_until = False, None, None, 0
        self.restore()
        for agent in self.runner.running.values():
            agent.stalled = False
        self.log("calm")
        for passed in range(CALM_PASSES):
            if self.finished():
                return
            self.pass_ci()
            self.land_queued()
            while self.open_questions():
                self.answer()
            while any(not a.stalled for a in self.runner.running.values()):
                self.end_an_agent()
            self.clock.t += so.REFRESH_SECONDS + 1
            self.step += 1
            self.tick()
            self.check_all()
            # Anything moving clears `blocked`, so one still there after a few calm passes is where the run stays.
            if passed >= 3 and (self.saved() or {}).get("blocked") and not self.runner.running:
                return
        check(False, f"the run neither ended nor blocked after {CALM_PASSES} calm passes")

    def check_end(self):
        """Invariant 5: what didn't finish waits on the user or on something only they or another session move."""
        run = self.saved()
        for slug, t in run["tasks"].items():
            check(t["final"] or t["held"], f"{slug}: still in flight at the end")
            check(t["final"] or t["held"] in self.open_questions(), f"{slug}: held on {t['held']}, which is answered")
        done = {s for s in self.tasks if self.state_on_main(s).startswith("done")}
        waits = {s for s, t in run["tasks"].items() if t["held"] or (t["final"] and t["final"]["state"] != "merged")}
        # One the user released in flight may have merged without being marked done: it is theirs to sort out.
        waits |= {s for s, m in self.tasks.items() if m["needs"]} | self.other_claims | self.released
        for slug, meta in self.tasks.items():  # in dependency order
            if slug not in done and any(p in waits for p in meta["after"]):
                waits.add(slug)
        left = [s for s in self.tasks if s not in done and s not in waits]
        if self.settings["targets"]:
            left = [s for s in left if s in run["tasks"]]
        check(not left, f"never finished, with nothing holding them: {', '.join(left)}")


def pytest_generate_tests(metafunc):
    if "seed" not in metafunc.fixturenames:
        return
    one = metafunc.config.getoption("--dst-seed", default=None)
    count = metafunc.config.getoption("--dst-seeds", default=None) or int(os.environ.get("DST_SEEDS") or DEFAULT_SEEDS)
    metafunc.parametrize("seed", [one] if one is not None else range(count))


@pytest.mark.fake_only
def test_dst(seed, monkeypatch):
    SimHarness(seed, monkeypatch).run()


def merges_past_the_approved_commit(monkeypatch):
    request = so.Driver.request_merge

    def request_merge(self, slug, t):
        t["approved_head"] = None
        request(self, slug, t)
    monkeypatch.setattr(so.Driver, "request_merge", request_merge)


def forgets_held_prs_on_resume(monkeypatch):
    resume = so.Driver.resume

    def forgetful(self):
        self.run["tasks"] = {s: t for s, t in self.run["tasks"].items() if not t["held"]}
        resume(self)
    monkeypatch.setattr(so.Driver, "resume", forgetful)


# Each search starts at the first seed that catches the rule today, so it costs one run.
@pytest.mark.fake_only
@pytest.mark.parametrize("breaks, seeds, caught", [(merges_past_the_approved_commit, range(18, 200), "past the approved"),
                                                  (forgets_held_prs_on_resume, range(33, 200), "its record is gone")])
def test_dst_invariants_catch_a_broken_rule(breaks, seeds, caught, monkeypatch):
    breaks(monkeypatch)
    for seed in seeds:
        try:
            SimHarness(seed, monkeypatch).run()
        except Violation as e:
            # The first line is the violation; the trace and notices below it may hold the same words.
            assert caught in str(e).splitlines()[0], str(e)
            return
    pytest.fail(f"no seed of {seeds} caught it")
