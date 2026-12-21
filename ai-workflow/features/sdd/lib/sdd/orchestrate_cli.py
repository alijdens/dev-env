"""Runs ready tasks of the task workflow end to end with headless agents, without a model in the loop.

The `sdd orchestrate` command line: parsing and the commands, over the driver of `sdd.orchestrate`.
"""
import argparse
import contextlib
import http.server
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading

from .errors import Error
from .ops import queries
from .ops.common import latest_main
from .ops.review import pr_markers, review_round
from .ops.settings import PUSH_DROPPED, config, host_config
from .orchestrate import (DEFAULT_MODELS, FINDINGS_REF, MERGE_POLICIES, OWNER_REFS, REPLAN_LIMIT, REWORK_REFS, RUN_NAME_RE, WAIT_DRIVER_GONE,
                          WAIT_ENDED, WAIT_NEEDS_YOU, ClaudeRunner, Driver, Notifier, alive, claim_run, claim_verdict, describe_holder,
                          duration, earlier_starts, every_task, free_name, left_by_ended_run, left_unfinished, let_go, local_time, orphan_hint, report,
                          resume_hint, watch)
from .ports import HOSTS, FileRuns, GitVcs, VcsError
from .project import REMOTE, Project, RevProject

HERE = os.path.dirname(os.path.realpath(__file__))
# The detached driver runs the entrypoint, two levels up from lib/sdd as in the feature and the rendered install alike.
ENTRYPOINT = os.path.normpath(os.path.join(HERE, "..", "..", "bin", "sdd-orchestrate"))
UI_PORT = 8765
ALLOW_OUTSIDE_HELP = ("take tasks that wait on prerequisites the run won't do itself (not in it, skipped for their `needs`, "
                      "in progress elsewhere), and wait for those to be done; without it, such tasks are refused")

# The progress page only reads `status.json`: changing the run goes through the commands.
UI_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>sdd orchestrate</title>
<style>
:root { --bg: #fafaf9; --fg: #1c1917; --muted: #78716c; --line: #e7e5e4; --card: #fff; --warn: #b45309; --ok: #15803d; --bad: #b91c1c; --run: #2563eb; }
@media (prefers-color-scheme: dark) { :root { --bg: #1c1917; --fg: #f5f5f4; --muted: #a8a29e; --line: #44403c; --card: #292524; --warn: #f59e0b; --ok: #4ade80; --bad: #f87171; --run: #60a5fa; } }
body { margin: 0; padding: 16px; background: var(--bg); color: var(--fg); font: 14px/1.45 system-ui, sans-serif; }
main { max-width: 960px; margin: 0 auto; }
h1 { font-size: 18px; margin: 0 0 4px; } h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); margin: 20px 0 6px; }
.meta { color: var(--muted); } .blocking { border-left: 3px solid var(--warn); }
table { width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--line); }
td, th { text-align: left; padding: 6px 8px; border-top: 1px solid var(--line); vertical-align: top; } th { border-top: 0; color: var(--muted); font-weight: 500; }
.merged { color: var(--ok); } .user { color: var(--warn); } .closed { color: var(--muted); } .dropped { color: var(--bad); } code { font-size: 12px; }
.wrap { overflow-x: auto; } ul { margin: 0; padding-left: 18px; }
#graph { background: var(--card); border: 1px solid var(--line); padding: 8px; } #graph svg { display: block; }
.node rect { fill: var(--card); stroke: var(--line); stroke-width: 1.5; } .node text { fill: var(--fg); font-size: 12px; } .node .sub { fill: var(--muted); font-size: 11px; }
.node.ready rect { stroke: var(--muted); } .node.flight rect { stroke: var(--run); stroke-width: 2.5; } .node.held rect { stroke: var(--warn); stroke-width: 2.5; }
.node.merged rect { stroke: var(--ok); } .node.user rect { stroke: var(--warn); } .node.closed rect { stroke: var(--muted); stroke-dasharray: 4 3; }
.node.ended rect { stroke: var(--bad); } .node.blocked { opacity: .65; }
.edge { fill: none; stroke: var(--muted); stroke-width: 1.2; opacity: .7; } #arrow path { fill: var(--muted); }
.legend span { margin-right: 12px; } .legend i { display: inline-block; width: 10px; height: 10px; border: 2px solid; border-radius: 2px; margin-right: 4px; vertical-align: -1px; }
</style></head><body><main>
<h1>sdd orchestrate</h1><div class="meta" id="head">loading…</div>
<div id="alerts"></div>
<h2>In flight</h2><div class="wrap"><table id="flight"></table></div>
<h2>Graph</h2><div class="meta legend"><span><i style="border-color: var(--run)"></i>in flight</span><span><i style="border-color: var(--warn)"></i>held</span>
<span><i style="border-color: var(--muted)"></i>next to start</span><span><i style="border-color: var(--line)"></i>waiting</span><span><i style="border-color: var(--ok)"></i>merged</span>
<span><i style="border-color: var(--warn)"></i>left to you</span><span><i style="border-color: var(--muted); border-style: dashed"></i>closed by you</span>
<span><i style="border-color: var(--bad)"></i>ended otherwise</span></div><div class="wrap" id="graph"></div>
<h2>Queue</h2><div class="wrap"><table id="queue"></table></div>
<h2>Questions raised during the run</h2><ul id="raised"></ul>
<h2>Done</h2><div class="wrap"><table id="done"></table></div>
<h2>Agents</h2><div class="wrap"><table id="agents"></table></div>
<h2>Notices</h2><ul id="notices"></ul>
</main><script>
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const dur = s => { const m = Math.round(s / 60); return m < 60 ? m + " min" : Math.floor(m / 60) + " h " + (m % 60) + " min"; };
const ago = t => dur(Date.now() / 1000 - t);
const when = t => new Date(t * 1000).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"});
// status.json is as old as the driver's last pass: the time since then goes to what is still going.
const times = (x, at) => { const t = x.time; if (!t) return "";
  const late = t.now ? Math.max(0, Date.now() / 1000 - at) : 0, agents = {...t.agents};
  if (t.now && t.now !== "user" && t.now !== "waiting") agents[t.now] = (agents[t.now] || 0) + late;
  const parts = Object.entries(agents).map(([r, s]) => r + " " + dur(s));
  const user = t.user + (t.now === "user" ? late : 0), waiting = t.waiting + (t.now === "waiting" ? late : 0);
  if (user) parts.push("on you " + dur(user));
  parts.push("waiting " + dur(waiting));
  return dur(t.total + late) + "<div class=meta>" + esc(parts.join(" · ")) + "</div>"; };
const rows = (el, head, items, fn) => { el.innerHTML = "<tr>" + head.map(h => "<th>" + h + "</th>").join("") + "</tr>" +
  (items.length ? items.map(fn).join("") : "<tr><td colspan=" + head.length + " class=meta>none</td></tr>"); };
// Columns by depth (a task sits right of everything it waits on), each column ordered by its parents' rows to keep edges short.
function drawGraph(el, g) {
  if (!g || !g.nodes.length) { el.innerHTML = "<span class=meta>none</span>"; return; }
  const parents = Object.fromEntries(g.nodes.map(n => [n.slug, []]));
  g.edges.forEach(([a, b]) => parents[b].push(a));
  const depth = {};
  const deep = s => { if (!(s in depth)) { depth[s] = 0; depth[s] = parents[s].length ? 1 + Math.max(...parents[s].map(deep)) : 0; } return depth[s]; };
  const cols = [];
  g.nodes.forEach(n => (cols[deep(n.slug)] ||= []).push(n));
  const pos = {}, W = 180, H = 42, GX = 56, GY = 12;
  const mean = s => parents[s].length ? parents[s].reduce((t, p) => t + pos[p].y, 0) / parents[s].length : 0;
  cols.forEach((col, x) => {
    if (x) col.sort((a, b) => mean(a.slug) - mean(b.slug));
    col.forEach((n, y) => pos[n.slug] = {x, y});
  });
  const px = p => p.x * (W + GX), py = p => p.y * (H + GY);
  const width = cols.length * (W + GX) - GX + 2, height = Math.max(...cols.map(c => c.length)) * (H + GY) - GY + 2;
  const cut = (t, n) => t.length > n ? t.slice(0, n - 1) + "…" : t;
  const sub = n => { const w = (n.state || "").split("; ");  // the arrows already say which prerequisites
    return w.every(x => x.startsWith("prerequisite ")) ? "waits on " + w.length + (w.length > 1 ? " tasks" : " task") : n.state || ""; };
  const kind = n => n.kind === "done" ? (["merged", "user", "closed"].includes(n.state) ? n.state : "ended") : n.kind === "queue" ? (n.state === "next free slot" ? "ready" : "blocked") : n.kind;
  const edges = g.edges.map(([a, b]) => {
    const x1 = px(pos[a]) + W + 1, y1 = py(pos[a]) + H / 2 + 1, x2 = px(pos[b]) - 1, y2 = py(pos[b]) + H / 2 + 1, m = (x1 + x2) / 2;
    return "<path class=edge marker-end='url(#arrow)' d='M" + x1 + "," + y1 + " C" + m + "," + y1 + " " + m + "," + y2 + " " + x2 + "," + y2 + "'/>";
  }).join("");
  const nodes = g.nodes.map(n => { const p = pos[n.slug], x = px(p) + 1, y = py(p) + 1;
    return "<g class='node " + kind(n) + "'><title>" + esc(n.slug + ": " + n.title + " (" + n.state + ")") + "</title><rect x=" + x + " y=" + y + " width=" + W +
      " height=" + H + " rx=6 /><text x=" + (x + 8) + " y=" + (y + 17) + ">" + esc(cut(n.slug, 26)) + "</text><text class=sub x=" + (x + 8) + " y=" + (y + 33) + ">" +
      esc(cut(sub(n), 30)) + "</text></g>"; }).join("");
  el.innerHTML = "<svg width=" + width + " height=" + height + " viewBox='0 0 " + width + " " + height + "'><defs><marker id=arrow viewBox='0 0 8 8' refX=8 refY=4 " +
    "markerWidth=7 markerHeight=7 orient=auto><path d='M0,0 L8,4 L0,8 z'/></marker></defs>" + edges + nodes + "</svg>";
}
async function load() {
  let s; try { s = await (await fetch("/status.json")).json(); } catch { return; }
  if (!s.settings) { document.getElementById("head").textContent = "no run yet"; return; }
  const st = s.finished ? "finished (" + s.finished.how + ")" : s.stopping ? "stopping" : s.usage_limit && !s.blocked ? "waiting on the usage limit, " +
    (s.usage_limit.trying ? "trying it again with " + s.usage_limit.trying : "until " + when(s.usage_limit.try_at)) : "running";
  const targets = Object.entries(s.targets || {}).map(([t, i]) => t + (i.reached ? " ✓" : i.paused ? " (paused)" : i.outside ? " (outside the run)" : "")).join(", ");
  const cmd = text => esc(text).replace(/`([^`]*)`/g, "<code>$1</code>");
  // A target paused before pauses carried their reason has `paused: true`.
  const why = (t, i) => typeof i.paused === "string" ? i.paused : "is paused: `sdd orchestrate continue --run " + s.run + " " + t + "` takes it on";
  document.getElementById("head").textContent = "run " + s.run + " · " + st + " · merge=" + s.settings.merge + " · review=" + ((s.settings.review_areas || []).join(",") || "none") + " · concurrency " + s.settings.concurrency + (targets ? " · targets: " + targets : "");
  const alerts = [...s.held.map(h => "<b>" + esc(h.slug) + "</b> (#" + h.pr + ") is held on question <b>" + esc(h.question) + "</b>"),
    ...s.blocking_questions.filter(b => !s.held.some(h => h.question === b.slug)).map(b => "question <b>" + esc(b.slug) + "</b> blocks " + esc(b.blocks.join(", ")) + ": " + esc(b.title)),
    ...Object.entries(s.targets || {}).filter(([, i]) => i.paused && !i.reached).map(([t, i]) => "target <b>" + esc(t) + "</b> " + cmd(why(t, i))),
    ...Object.entries(s.targets || {}).filter(([, i]) => i.outside && i.outside.blocking && !i.reached).map(([t, i]) => "target <b>" + esc(t) + "</b> " + cmd(i.outside.text))];
  document.getElementById("alerts").innerHTML = alerts.length ? "<h2>Needs you</h2><table class=blocking>" + alerts.map(a => "<tr><td>" + a + "</td></tr>").join("") + "</table>" : "";
  rows(document.getElementById("flight"), ["Task", "Step", "For", "Picked up", "In progress", "PR", "Model"], [...s.in_flight, ...s.held], f =>
    "<tr><td>" + esc(f.slug) + "<div class=meta>" + esc(f.title) + "</div></td><td>" + (f.question ? "held on " + esc(f.question) : esc(f.step) + (f.round ? " r" + f.round : "") +
    (f.paused ? " (paused)" : "")) + (f.user_review ? " · your review at the end" : "") + "</td><td>" + (f.since ? ago(f.since) : "") + "</td><td>" + when(f.picked) + "</td><td>" + times(f, s.at) + "</td><td>" +
    (f.pr ? "#" + f.pr : "") + "</td><td>" + esc(f.question ? "" : f.model || "default") + "</td></tr>");
  drawGraph(document.getElementById("graph"), s.graph);
  rows(document.getElementById("queue"), ["Task", "Target", "Waits on"], s.queue, q =>
    "<tr><td>" + esc(q.slug) + "<div class=meta>" + esc(q.title) + "</div></td><td>" + esc(q.target || "") + "</td><td>" + esc(q.waits) + "</td></tr>");
  document.getElementById("raised").innerHTML = s.raised_questions.map(q => "<li><b>" + esc(q.slug) + "</b>: " + esc(q.title) + "</li>").join("") || "<li class=meta>none</li>";
  rows(document.getElementById("done"), ["Task", "PR", "Risk", "Outcome", "Picked up", "Took"], s.done, d =>
    "<tr><td>" + esc(d.slug) + "</td><td>" + (d.pr ? "#" + d.pr : "") + "</td><td>" + esc(d.risk || "") + "</td><td class=" + esc(d.state) + ">" + esc(d.state) + ": " + esc(d.reason) +
    "</td><td>" + when(d.picked) + "</td><td>" + times(d, s.at) + "</td></tr>");
  const agents = [...s.in_flight, ...s.held, ...s.done].flatMap(x => (x.agents || []).map(a => ({...a, slug: x.slug}))).sort((a, b) => b.started - a.started);
  rows(document.getElementById("agents"), ["Task", "Agent", "Started", "Took", "Model", "Session"], agents, a =>
    "<tr><td>" + esc(a.slug) + "</td><td>" + esc(a.role) + (a.round ? " r" + a.round : "") + "</td><td>" + when(a.started) + "</td><td>" +
    (a.ended ? dur(a.ended - a.started) : "running " + ago(a.started)) + "</td><td>" + esc(a.model || "default") + "</td><td><code>" + esc(a.session) + "</code>" + (a.resumed ? " <span class=meta>(resumed)</span>" : "") + "</td></tr>");
  document.getElementById("notices").innerHTML = s.notices.slice().reverse().map(n => "<li" + (n.blocking ? " class=blocking" : "") + ">" +
    "<span class=meta>" + ago(n.at) + " ago</span> " + esc(n.text) + "</li>").join("") || "<li class=meta>none</li>";
}
load(); setInterval(load, 3000);
</script></body></html>
"""


# --- the commands --------------------------------------------------------------------------------


class Ports:
    """What the commands reach the world through: tests hand in fakes by replacing `PORTS`
    (adr: 2026-12-17-ports-and-dst-for-sdd-testing)."""

    def cwd(self):
        return os.getcwd()

    def vcs(self, path):
        return GitVcs(path)

    def runs(self, base):
        return FileRuns(base)

    def host(self, vcs):
        """The hosting service the checkout's `sdd-host:` line names, for its PRs."""
        name, method, auto = host_config(vcs)
        return HOSTS[name](vcs.path, method, auto)

    def driver(self, repo, store, **kw):
        return Driver(repo, store, vcs=self.vcs(repo), **kw)


PORTS = Ports()


def repo_and_runs():
    """The user's checkout and its runs, each with its state in a subdirectory of the git common dir's `sdd-orchestrate`."""
    vcs = PORTS.vcs(PORTS.cwd())
    top = vcs.toplevel()
    common = os.path.realpath(vcs.git_common_dir())
    # The user's checkout, not a worktree of it: the run's worktrees sit next to it.
    repo = os.path.dirname(common) if os.path.basename(common) == ".git" else top
    return repo, PORTS.runs(os.path.join(common, "sdd-orchestrate"))


def unfinished(runs):
    return [name for name, state in unfinished_states(runs) if name]


def unfinished_states(runs):
    return [(name, state) for name, state in runs.states() if not state.get("finished")]


def pick_run(runs, name):
    """The run a command is about: the one named, else the only unfinished one, else the last one."""
    known = runs.names()
    if name:
        if name not in known:
            raise Error(f"no run {name}" + (f"; the runs are {', '.join(known)}" if known else ""))
        return runs.store(name)
    going = unfinished(runs)
    if len(going) > 1:
        raise Error(f"several runs are going ({', '.join(going)}): name one with --run")
    if not (going or known):
        raise Error("no run yet: `sdd orchestrate start`")
    return runs.store((going or known)[-1])


def main_data(proj):
    """The data as the remote main has it, fetched if within reach (the user's checkout may be behind); local-mode data
    has no main: as it is."""
    return proj if proj.mode == "local" else RevProject(proj, latest_main(proj.repo))


def new_run_name(runs, args):
    if args.run:
        if not RUN_NAME_RE.match(args.run):
            raise Error(f"--run {args.run}: use lowercase kebab-case")
        return args.run
    return free_name(runs, (args.target or args.slugs or ["all"])[0])


def free_port(start):
    """The first port from `start` nothing listens on: each run serves its own page."""
    for port in range(start, start + 20):
        with contextlib.suppress(OSError), socket.socket() as s:
            s.bind(("127.0.0.1", port))
            return port
    return None


def parse_budget(text):
    if text is None:
        return None
    m = re.fullmatch(r"(\d+)([hm]?)", text)
    if not m:
        raise Error(f"--budget {text}: give a number of tasks or a duration like 90m or 3h")
    n, unit = int(m.group(1)), m.group(2)
    return {"tasks": n} if not unit else {"seconds": n * (3600 if unit == "h" else 60)}

def detach(cmd, cwd, log):
    with open(log, "a") as out:
        return subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True).pid


def keep_report(store):
    """Moves an ended run's report aside, under the first name no earlier one has; None when it has none."""
    n = 1
    while store.read_text(f"report-{n}.md") is not None:
        n += 1
    text = store.read_text("report.md")
    if text is None:
        return None
    store.write_text(f"report-{n}.md", text)
    store.remove("report.md")
    return os.path.join(store.dir, f"report-{n}.md")


def restart_line(name, args, driver, report):
    s, run = driver.settings, driver.run
    flags = {"--merge": args.merge, "--approve": args.approve, "--concurrency": args.concurrency, "--review-area": args.review_area,
             "--budget": args.budget, "--replan-limit": args.replan_limit, "--model-light": args.model_light, "--model-default": args.model_default,
             "--model-stronger": args.model_stronger, "--push-dropped": args.push_dropped, "--target": args.target, "the tasks given": args.slugs}
    given = [flag for flag, value in flags.items() if value not in (None, [])]
    budget = s["budget"] or {}
    budget = f"{budget['tasks']} tasks" if budget.get("tasks") is not None else f"{budget['seconds'] // 60}m" if budget else "none"
    own = "the agent tool's own"
    models = ", ".join(f"{k}={v or own}" for k, v in s["models"].items())
    n, kind = (len(run["targets"]), "target") if run["targets"] else (len(run["allowed"]), "task")
    scope = f"{n} {kind}{'' if n == 1 else 's'}" + ("" if run["targets"] or s["slugs"] else ": every startable task, and those added to it")
    return (f"starting ended run {name} again with its earlier settings" + (f", but for what {', '.join(given)} replaced" if given else "")
            + f": merge={s['merge']}, approve={'yes' if s['approve'] else 'no'}, concurrency {s['concurrency']}, "
            f"review={','.join(s['review_areas']) or 'none'}, budget {budget}, replan limit {s['replan_limit']}, models {models}, "
            f"push-dropped={s.get('push_dropped', PUSH_DROPPED[0])}; over {scope}"
            + (f"; its report is now {report}" if report else ""))


def chosen_start(args):
    """`--fresh` or `--from` as the driver takes them, or None."""
    if args.fresh:
        return {"fresh": True}
    if not args.from_ref:
        return None
    if args.from_ref not in ("local", "remote") and len({*args.slugs, *(getattr(args, "target", None) or [])}) != 1:
        raise Error(f"--from {args.from_ref} is one task's: give that task alone")
    return {"from": args.from_ref}


def given_command(args, run=None):
    """The command as given, for the `--force` one the refusal prints."""
    words = ["sdd", "orchestrate", *(a for a in sys.argv[1:] if a != "--force")]
    return shlex.join(words + (["--run", run] if run and not args.run else []))


def cmd_start(args):
    repo, runs = repo_and_runs()
    choice = chosen_start(args)
    given = list(dict.fromkeys(args.slugs + args.target))
    if choice and not given:
        raise Error("--fresh and --from apply to the tasks named with them: name the tasks or targets")
    name = new_run_name(runs, args)
    created = name not in {n for n, _ in runs.entries()}
    store = runs.store(name)
    previous = store.read("run.json")
    driver = PORTS.driver(repo, store, runner=ClaudeRunner(args.agent_command, run=name), notifier=Notifier(name))
    if previous and not previous.get("finished"):
        if alive(previous.get("pid")) and previous.get("pid") != os.getpid():
            raise Error(f"run {name} is already going (pid {previous['pid']}); `sdd orchestrate status --run {name}` shows it")
        if args.force or choice:
            raise Error(f"run {name} didn't end: --force, --fresh and --from go on `sdd orchestrate add` once it is going again")
        print(f"resuming run {name} (its settings stand; `sdd orchestrate stop --run {name}` ends it)", file=sys.stderr)
        driver.resume()
    else:
        # The flags, else what the user chose for the run when it was started before, else the repo's lines as the
        # checkout the run starts from has them, else the built-in defaults; scope alike, with no repo line
        # (adr: 2026-12-01-run-settings-default-per-repo-chosen-per-run).
        earlier = (previous or {}).get("settings") or {}
        merge = args.merge or earlier.get("merge", "none")
        if merge not in MERGE_POLICIES:
            raise Error(f"--merge must be one of {', '.join(MERGE_POLICIES)}")
        for other, state in unfinished_states(runs):
            if other != name and not alive(state.get("pid")):
                print(f"run {other or '(unnamed)'} didn't end and its driver isn't running: {resume_hint(runs, other, state)}; "
                      "until then, a run that covers its tasks takes their PRs on", file=sys.stderr)
        repo_config = config(PORTS.vcs(repo))
        models = {**DEFAULT_MODELS, **repo_config["models"], **earlier.get("models", {}),
                  **{k: v for k, v in (("light", args.model_light), ("default", args.model_default), ("stronger", args.model_stronger)) if v}}
        review_areas = earlier["review_areas"] if "review_areas" in earlier else repo_config["review_areas"]
        if args.review_area:
            review_areas = [] if args.review_area == ["none"] else args.review_area
        # An area with an empty segment (`web/ui/`) would cover nothing, and the run would merge what it reads as reviewed.
        bad = [a for a in review_areas if a == "none" or a.split() != [a] or any(c in a for c in ",[]") or "" in a.split("/")]
        if bad:
            raise Error(f"invalid review area {bad[0]!r}: `--review-area` and the repo's `sdd-review-areas:` take paths like web/ui, without whitespace, "
                        "commas, brackets or a leading, trailing or doubled `/`; the flag also takes `none` alone")
        targets, slugs, added = args.target, args.slugs, []
        if previous and not (targets or slugs):
            targets, slugs = list(earlier.get("targets") or []), list(earlier.get("slugs") or [])
            if targets:
                slugs = []  # a run with targets ignored the slugs it was also given: they weren't its scope
            elif slugs:
                slugs = list(dict.fromkeys(slugs + previous.get("added", [])))
            elif not targets:
                added = previous.get("added", [])
        push_dropped = args.push_dropped or earlier.get("push_dropped") or repo_config.get("push_dropped") or PUSH_DROPPED[0]
        settings = {"targets": targets, "slugs": slugs, "merge": merge, "push_dropped": push_dropped,
                    "concurrency": args.concurrency if args.concurrency is not None else earlier.get("concurrency", 1),
                    "approve": args.approve == "yes" if args.approve else earlier.get("approve", True),
                    "budget": parse_budget(args.budget) if args.budget else earlier.get("budget"),
                    "replan_limit": args.replan_limit if args.replan_limit is not None else earlier.get("replan_limit", REPLAN_LIMIT),
                    "models": models, "review_areas": review_areas}
        try:
            # Read before `start` replaces the ended run's state: nothing else records these tasks.
            taken = driver.start(settings, added=added, stored=bool(previous) and not (args.target or args.slugs),
                                 left=left_unfinished(previous or {}, named=(args.target or []) + (args.slugs or [])),
                                 outside_ok=args.allow_outside_prereqs, let_go=let_go(previous or {}), earlier=earlier_starts(previous or {}),
                                 given=given, force=args.force, choice=choice, command=given_command(args))
        except Error:
            if created:  # a leftover directory would take the run's name from the next start (`free_name`)
                store.drop()
            raise
        store.remove("status.json")
        if taken:
            print("forcing:\n" + "\n".join(taken))
        if previous:
            print(restart_line(name, args, driver, keep_report(store)), file=sys.stderr)
    port = free_port(args.ui_port) if args.ui_port else None
    if args.ui_port and not port:
        print(f"progress page not served (ports {args.ui_port} to {args.ui_port + 19} are taken); `sdd orchestrate ui --run {name} --port N` serves it", file=sys.stderr)
    url = f"http://127.0.0.1:{port}/" if port else None
    if args.detach:
        # The run is set up and checked here, so a bad input fails in the caller's terminal; the
        # detached child resumes it and outlives the session that launched it.
        driver.run["pid"] = None
        driver.save()
        log = os.path.join(store.dir, "driver.log")
        pid = detach([sys.executable, ENTRYPOINT, "start", "--run", name, "--ui-port", str(port or 0), "--agent-command", args.agent_command], repo, log)
        print(f"run {name} started (pid {pid}); log {log}" + (f"; progress page {url}" if url else ""))
        return
    if url:
        try:
            server = serve(store, port)
            threading.Thread(target=server.serve_forever, daemon=True).start()
        except OSError as e:
            url = None
            print(f"progress page not served (port {port}: {e.strerror}); `sdd orchestrate ui --run {name} --port N` serves it", file=sys.stderr)
    driver.run["ui"] = url
    print(f"run {name}: state in {store.dir}" + (f"; progress page {url}" if url else ""), file=sys.stderr)
    driver.loop()
    print(store.read_text("report.md"))


def cmd_status(args):
    _, runs = repo_and_runs()
    going = unfinished(runs)
    stores = [pick_run(runs, args.run)] if args.run or args.json or len(going) <= 1 else [runs.store(n) for n in going]
    for store in stores:
        print_status(store, args.json)


def print_status(store, as_json):
    name = os.path.basename(store.dir)
    status = store.read("status.json")
    if not status:
        raise Error(f"run {name} has no status yet")
    if as_json:
        print(json.dumps(status))
        return
    state = ("finished: " + status["finished"]["how"] if status["finished"] else "stopping" if status["stopping"] else
             "running" if alive(status["pid"]) else f"not running (`start --run {name}` resumes it)")
    print(f"run {name} {state}; merge={status['settings']['merge']}, review={','.join(status['settings'].get('review_areas') or []) or 'none'}, "
          f"concurrency {status['settings']['concurrency']}"
          + (f"; progress page {status['ui']}" if status.get("ui") and not status["finished"] else ""))
    def later(row):
        return " · your review at the end" if row.get("user_review") else ""
    for f in status["in_flight"]:
        print(f"  {f['slug']}\t{f['step']}{' r' + str(f['round']) if f['round'] else ''}{later(f)}"
              f"\t{'#' + str(f['pr']) if f['pr'] else ''}{'  (paused)' if f['paused'] else ''}")
    for h in status["held"]:
        print(f"  {h['slug']}\theld on {h['question']}{later(h)}\t#{h['pr']}")
    blocked = status.get("blocked")
    if blocked and not status["finished"]:
        print(f"  blocked for {round((status['at'] - blocked['since']) / 60)} min, waiting on:")
        for slug, reasons in blocked["holds"].items():
            print(f"    {slug}: {'; '.join(reasons)}")
    limit = status.get("usage_limit")
    if limit and not blocked and not status["finished"]:
        until = (f"one agent is trying it again ({limit['trying']})" if limit["trying"] else
                 f"starts no agent until {local_time(limit['try_at'])}")
        print(f"  waiting on the usage limit for {duration(status['at'] - limit['since'])} ({limit['message']}): {until}")
    for q in status["queue"][:10]:
        print(f"  next: {q['slug']}\t{q['waits']}")
    for d in status["done"]:
        print(f"  {d['slug']}\t{d['state']}: {d['reason']}")
    if status.get("new_on_main"):
        print(f"  new on main: {', '.join(status['new_on_main'])}"
              + (f" (`{status['add_new_on_main']}` takes them in)" if status.get("add_new_on_main") else ""))
    for n in status["notices"][-5:]:
        print(f"  {'!' if n['blocking'] else '-'} {n['text']}")


def going_run(args):
    _, runs = repo_and_runs()
    store = pick_run(runs, args.run)
    if (store.read("run.json") or {}).get("finished"):
        raise Error(f"run {os.path.basename(store.dir)} is finished")
    return store


def control_cmd(fn):
    def cmd(args):
        going_run(args).update_control(lambda c: fn(c, args))
    return cmd


def set_stop(c, args):
    c["stop"] = True
    c["stop_now"] = c.get("stop_now") or args.now


def set_pause(c, args):
    c["paused"] = sorted(set(c.get("paused", [])) | {args.slug})


def set_resume(c, args):
    c["paused"] = [s for s in c.get("paused", []) if s != args.slug]


def set_targets(c, args):
    c["targets"] = args.slugs


def set_continue(c, args):
    c.setdefault("continue", []).append(args.target)


def cmd_concurrency(args):
    if args.n < 1:
        raise Error(f"concurrency {args.n}: give a number of tasks, 1 or more")
    store = going_run(args)
    current = store.read("run.json")["settings"]["concurrency"]
    replaced = []

    def ask(c):
        replaced.append(c.get("concurrency", current))  # a request not applied yet is what this one replaces
        c["concurrency"] = args.n

    store.update_control(ask)
    print(f"asked run {store.name} to run {args.n} task{'' if args.n == 1 else 's'} at once (now {replaced[0]}); it applies it at its next pass")


def cmd_add(args):
    """Asks a run going to take tasks in at its next pass. The slugs are checked against main here, so a typo fails
    in the user's terminal; the driver decides the rest on its own fresh view of main."""
    repo, _ = repo_and_runs()
    store = going_run(args)
    name = store.name
    data = main_data(Project.open(PORTS.vcs(repo))).snapshot()
    on_main = {t["slug"]: t for t in queries.list_tasks(data.files)}
    unknown = [s for s in args.slugs if s not in on_main]
    if unknown:
        raise Error(f"not tasks on main: {', '.join(unknown)}")
    slugs = list(dict.fromkeys(args.slugs))
    choice = chosen_start(args)
    driver = PORTS.driver(repo, store)
    driver.list = on_main
    forced, taken = driver.taking_back(slugs, args.force, choice or {}, given_command(args, name))
    if not args.allow_outside_prereqs:
        refuse_outside_prereqs_of_add(repo, store, data, on_main, slugs, forced)

    def add(c):
        if c.get("stop") or c.get("stop_now"):
            raise Error(f"run {name} is stopping")
        c["add"] = list(dict.fromkeys(c.get("add", []) + slugs))
        if forced:
            c["force"] = {**c.get("force", {}), **forced}
        if choice:
            c["chosen"] = {**c.get("chosen", {}), **{s: choice for s in slugs if s not in forced}}

    store.update_control(add)
    if taken:
        print("forcing:\n" + "\n".join(taken))
    print(f"asked run {name} to add {', '.join(slugs)}; it takes them at its next pass")


def refuse_outside_prereqs_of_add(repo, store, data, tasks, slugs, forced):
    """`Driver.refuse_outside_prereqs` for an add, from the run's saved state with the tasks taken in as `Driver.add`
    takes them, against main as it is now (`data`, its snapshot): one in progress is the run's only when it would take
    its PR on (`not_addable`, then `out_of_reach`). Nothing is saved: the driver decides the add on its own."""
    d = PORTS.driver(repo, store)
    d.list, run = tasks, d.run
    for s in [t for t in run.get("targets") or {} if t in tasks] + slugs:
        d.closures[s] = set(queries.ready(data, s).data.get("closure") or [])

    def taken_on(s):
        # What a run here left, `left_to_others` checks itself, given or not.
        return tasks[s]["state"] == "in-progress" and s not in forced and not d.holder(s) and not d.not_addable(s) and not d.out_of_reach(s)

    run["forced"] = {**run.get("forced", {}), **forced}
    run["take_on"] = run.get("take_on", []) + [s for s in slugs if taken_on(s)]
    if run.get("targets"):
        run["targets"].update({s: {} for s in slugs})
    else:
        run["allowed"] = (run.get("allowed") or []) + slugs
    run["added"] = run.get("added", []) + slugs
    d.refuse_outside_prereqs(slugs, "add")


def cmd_rework(args):
    """Posts the user's review as the PR's next review round and asks for a run to take the PR on."""
    repo, runs = repo_and_runs()
    for name, state in unfinished_states(runs):
        t = (state.get("tasks") or {}).get(args.slug)
        if t and not t.get("final"):
            hint = "" if alive(state.get("pid")) else f" (its driver isn't running: {resume_hint(runs, name, state)})"
            raise Error(f"{args.slug} is in flight in run {name or '(unnamed)'}{hint}: rework is for a PR no run is working on")
    vcs = PORTS.vcs(repo)
    host = PORTS.host(vcs)
    prs = [str(n) for n in host.pr_find(args.slug)]
    if len(prs) != 1:
        raise Error(f"{args.slug}: {'no open PR' if not prs else 'several open PRs: ' + ', '.join(prs)}")
    pr = prs[0]
    proj = Project.open(vcs)
    if proj.mode == "local":
        raise Error("local mode: the data isn't shared, there is no main to read")
    # The user's checkout may be behind the task's claim.
    r = review_round(main_data(proj), vcs, host, args.slug, pr=int(pr))
    # A fix worker reads only the round's last review, so a second one would hide the findings no fix answered yet: the user's
    # join them as a plain comment, which the run that takes the PR on gives that worker.
    joins = r["next"] in ("fix", "final-fix")
    rnd = r["round"] if joins or r["next"] == "review" else r["round"] + 1
    # Only a review of the user's gets past the round cap, so there it starts a round and names the one it would hide.
    last = pr_markers(host, pr)[-1] if r["next"] == "stop" else None
    unanswered = (f"The findings of round {r['round']}'s review (comment {last.id}, `sdd host comment-get {pr} {last.id}`), which no fix answered "
                  "yet, are this round's too: read them, and fix or reject each as any review's.\n\n") if last and last.kind == "sdd-review" else ""
    head = [sha for sha, _ in vcs.ls_remote(REMOTE, f"refs/heads/{args.slug}")]
    if not head:
        raise Error(f"{args.slug}: no branch {args.slug} on {REMOTE}")
    if args.file:
        with open(args.file) as f:
            text = f.read().strip()
        count = max(1, len(re.findall(r"^(?:[-*]|\d+[.)])\s", text, re.M)))
    else:
        text, count = "\n".join(f"{i}. {m}" for i, m in enumerate(args.message, 1)), len(args.message)
    first = (f"## Findings by the user: {args.slug}, with round {rnd}'s review, which no fix answered yet\n\n" if joins else
             f"<!-- sdd-review pr={pr} round={rnd} commit={head[0]} findings=0/0/{count}/0 source=user -->\n"
             f"## Review: {args.slug}, round {rnd}, by the user\n\n")
    cid = host.comment_post(pr, f"{first}{unanswered}Each finding below is to be fixed: one that can't be done as asked, or looks wrong, is a hold, "
                                f"not a rejection (`role-fix.md`).\n\n{text}\n")
    vcs.push(REMOTE, f"{head[0]}:{REWORK_REFS}{args.slug}/{f'{FINDINGS_REF}{cid}' if joins else rnd}")
    what = f"findings on PR #{pr}, to be fixed with round {rnd}'s, which no fix answered yet" if joins else f"round {rnd} review on PR #{pr}"
    print(f"posted your {what} (comment {cid}); {rework_taker(repo, runs, args.slug, pr)}")


def cmd_claims(args):
    """Every task in progress on main, with the run that has it and whether anyone works on it, so an orphaned claim is
    told from a live one."""
    repo, runs = repo_and_runs()
    vcs = PORTS.vcs(repo)
    files = main_data(Project.open(vcs)).snapshot().files
    tasks = [t for t in queries.list_tasks(files) if t["state"] == "in-progress"]
    questions = [q for q in queries.questions(files, include_all=True).rows if q["state"] == "open"]
    # The lock names the run that took the PR on, which may not be the one that claimed it.
    locks = lock_holders(vcs) if tasks else {}
    host = PORTS.host(vcs) if tasks else None
    states = runs.states()
    rows = []
    for t in tasks:
        slug = t["slug"]
        holder = locks.get(slug) or claim_run(t.get("claimed"))
        verdict, why, held = claim_verdict(states, slug, holder)
        if args.orphaned and verdict != "orphaned":
            continue
        host_name, _, name = (holder or "").rpartition(":")
        prs = host.pr_find(slug)
        q = next((q["slug"] for q in questions if slug in q["blocks"] or q["slug"] == held), None)
        row = {"slug": slug, "run": name or None, "host": host_name or None, "verdict": verdict, "why": why,
               "pr": int(prs[0]) if prs else None, "question": q}
        rows.append({**row, "next": orphan_hint(runs, slug, row, locks.get(slug)) if verdict == "orphaned" else None})
    if args.json:
        print(json.dumps(rows))
        return
    width = max((len(r["slug"]) for r in rows), default=0)
    for r in rows:
        pr = f"PR #{r['pr']}" if r["pr"] else "no PR"
        if r["verdict"] == "outside a run":
            line = r["why"] + (f" ({pr})" if r["pr"] else "")
        elif r["verdict"] == "unknown":
            line = f"run {r['run']} on {r['host']}: {r['why']}" + (f" ({pr})" if r["pr"] else "")
        elif r["verdict"] == "running":
            line = f"run {r['run']}: running ({pr})"
        else:
            line = f"run {r['run']}: {r['why']} → orphaned ({pr})" + (f", waits for an answer to question {r['question']}" if r["question"] else "")
        print(f"{r['slug']:<{width}}  {line}")
    for r in rows:
        if r["next"]:
            print(f"{r['slug']}: {r['next']}", file=sys.stderr)


def lock_holders(vcs):
    """Who holds each task's lock on the remote, by slug: `<host>:<run>`, as `Driver.lock_holder` reads one."""
    try:
        listed = vcs.ls_remote(REMOTE, f"{OWNER_REFS}*")
    except VcsError:
        return {}  # no remote
    refs = {ref[len(OWNER_REFS):]: sha for sha, ref in listed}
    if refs:
        vcs.fetch(REMOTE, *(OWNER_REFS + slug for slug in refs), fetch_head=False)
    return {slug: vcs.log(sha, fmt="%s", limit=1)[0].split(" ", 1)[0] for slug, sha in refs.items()}


def rework_taker(repo, runs, slug, pr):
    """Who takes a sent-back PR on: the run holding its lock (on another machine, or one here that's gone,
    since a going one here is refused above), else a going run here whose tasks include it."""
    vcs, ref = PORTS.vcs(repo), f"{OWNER_REFS}{slug}"
    try:
        sha = [sha for sha, _ in vcs.ls_remote(REMOTE, ref, retry=False)]
    except VcsError:
        sha = []
    if sha:
        holder = ""
        with contextlib.suppress(VcsError):
            vcs.fetch(REMOTE, ref, retry=False, fetch_head=False)
            holder = vcs.log(sha[0], fmt="%s", limit=1)[0].split(" ", 1)[0]
        return f"{describe_holder(holder)} is working on PR #{pr} and takes your review on; if that run is gone, `git push {REMOTE} :{ref}` frees it"
    states = runs.states()
    going = [(n, s) for n, s in states if n and not s.get("finished") and alive(s.get("pid"))]
    covering = [n for n, s in going if run_covers(repo, states, n, s, slug)]
    if covering:
        return (f"run {covering[0]} takes it on at its next refresh" if len(covering) == 1 else
                f"the first of runs {', '.join(covering)} to refresh takes it on")
    others = f" ({', '.join(n for n, _ in going)} {'doesn' if len(going) == 1 else 'don'}'t)" if going else ""
    return f"no going run covers {slug}{others}: `sdd orchestrate start --detach {slug}` takes it on"


def run_covers(repo, runs, name, state, slug):
    """`Driver.covers` from a run's saved state, with the targets' plan as main has it now."""
    targets = state.get("targets") or {}
    if slug in (state.get("left") or {}):
        return True
    if targets:
        data = main_data(Project.open(PORTS.vcs(repo))).snapshot()
        return any(slug in target_closure(data, t) for t in targets)
    if slug in (state.get("allowed") or []):
        return True
    return every_task(state) and bool(left_by_ended_run(runs, slug, name))


def target_closure(data, target):
    try:
        return queries.ready(data, target).data.get("closure") or []
    except Error:
        return []  # removed from main: the run pauses it, so it covers nothing


def cmd_report(args):
    _, runs = repo_and_runs()
    store = pick_run(runs, args.run)
    text = store.read_text("report.md")
    if text is not None:
        print(text)
        return
    status = store.read("status.json")
    if not status:
        raise Error("no run yet")
    print(report(status, []))


def cmd_wait(args):
    _, runs = repo_and_runs()
    code, lines = watch(pick_run(runs, args.run), args.since)
    print("\n".join(lines))
    return code


def cmd_ui(args):
    _, runs = repo_and_runs()
    server = serve(pick_run(runs, args.run), args.port)
    print(f"http://127.0.0.1:{args.port}/", file=sys.stderr)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


def serve(store, port):
    page = UI_PAGE.encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/status.json":
                body, kind = json.dumps(store.read("status.json") or {}).encode(), "application/json"
            elif self.path == "/":
                body, kind = page, "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)


def add_take_back_flags(parser):
    parser.add_argument("--force", action="store_true", help="take back a task a run here dropped that is still claimed and has no open PR, over "
                        "the drop and the claim; without it the command says what that would do. The user's call: a session shows them that and "
                        "runs --force only once they say yes")
    start = parser.add_mutually_exclusive_group()
    start.add_argument("--fresh", action="store_true", help="archive an earlier attempt's work and start from origin/main")
    start.add_argument("--from", dest="from_ref", metavar="REF", help="resume from this ref, or from the `local` or `remote` head of diverged ones")


def main():
    p = argparse.ArgumentParser(prog="sdd orchestrate", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    run_help = "the run (default: the only one going, else the last one)"
    s = sub.add_parser("start", help="start a run, or resume an unfinished one with --run; runs in the foreground until the run ends")
    s.add_argument("slugs", nargs="*", metavar="SLUG", help="limit the run to these tasks (their `needs` don't skip them)")
    s.add_argument("--run", metavar="NAME", help="the run's name: an unfinished run of that name resumes with its settings; an ended one starts "
                   "again over the same tasks with the same settings, the flags given replacing them, for instance once held questions are "
                   "answered (default: a new run, named after the first target or task)")
    s.add_argument("--target", nargs="+", action="extend", default=[], metavar="SLUG", help="targets in priority order: each with the tasks it waits on")
    s.add_argument("--concurrency", type=int, help="tasks in flight at once (default 1)")
    s.add_argument("--merge", help=f"merge PRs rated up to this risk: {', '.join(MERGE_POLICIES)} (default none)")
    s.add_argument("--approve", choices=["yes", "no"], help="approve PRs once their reviews pass (default yes)")
    s.add_argument("--review-area", nargs="+", action="extend", metavar="AREA", help="approve but never merge a PR in these areas or under them, in place of the "
                   "repo's `sdd-review-areas:` (default: that line, else none); `none`: no area waits for the user")
    s.add_argument("--budget", help="stop picking after this many tasks, or after a duration (90m, 3h); the run then stays until you stop it, "
                                         "unless its tasks are all done")
    s.add_argument("--replan-limit", type=int, help=f"tasks a target may gain during the run before it pauses (default {REPLAN_LIMIT})")
    s.add_argument("--model-light", help=f"model for workers of tasks marked light (default: the repo's `sdd-models:`, else {DEFAULT_MODELS['light']})")
    s.add_argument("--model-default", help="model for the rest (default: the repo's `sdd-models:`, else the agent tool's own default)")
    s.add_argument("--model-stronger", help=f"model from round 4 on (default: the repo's `sdd-models:`, else {DEFAULT_MODELS['stronger']})")
    s.add_argument("--agent-command", default=os.environ.get("SDD_AGENT_COMMAND", "claude"), help="the headless agent CLI (default claude)")
    s.add_argument("--detach", action="store_true", help="set the run up, then leave it running in the background and return; output goes to driver.log in the run's state")
    s.add_argument("--ui-port", type=int, default=UI_PORT, help=f"port of the progress page the run serves, or the next free one after it (default {UI_PORT}; 0: none)")
    s.add_argument("--allow-outside-prereqs", action="store_true", help=ALLOW_OUTSIDE_HELP)
    add_take_back_flags(s)
    s.add_argument("--push-dropped", choices=PUSH_DROPPED, help="what the run pushes of a dropped task's work to its branch: its commits, all of it "
                   "with the WIP commit of its uncommitted changes, or nothing (default: the repo's `sdd-push-dropped:`, else committed)")
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("status", help="where the run stands: in flight, held, next, done, recent notices (every run going, unless --run names one)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("stop", help="pick nothing new and let in-flight agents finish their step; --now also stops them. "
                       "The tasks in flight stay in progress, their work pushed, for the next run over them to take on")
    s.add_argument("--now", action="store_true")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=control_cmd(set_stop))

    s = sub.add_parser("pause", help="start no further agent on this task")
    s.add_argument("slug")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=control_cmd(set_pause))

    s = sub.add_parser("resume", help="undo pause")
    s.add_argument("slug")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=control_cmd(set_resume))

    s = sub.add_parser("concurrency", help="change how many tasks are in flight at once, from the run's next pass; lowering it stops nothing")
    s.add_argument("n", type=int)
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=cmd_concurrency)

    s = sub.add_parser("targets", help="replace the targets and their order")
    s.add_argument("slugs", nargs="+")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=control_cmd(set_targets))

    s = sub.add_parser("continue", help="resume a target paused on a significant re-plan, from its plan as it now stands")
    s.add_argument("target")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=control_cmd(set_continue))

    s = sub.add_parser("add", help="add tasks to the run at its next pass: in a run with targets as targets after its own, "
                       "else to its tasks (their `needs` don't skip them)")
    s.add_argument("slugs", nargs="+", metavar="SLUG")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.add_argument("--allow-outside-prereqs", action="store_true", help=ALLOW_OUTSIDE_HELP)
    add_take_back_flags(s)
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("ui", help="serve a run's progress page on its own (a run serves it too, unless started with --ui-port 0)")
    s.add_argument("--port", type=int, default=UI_PORT)
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=cmd_ui)

    s = sub.add_parser("rework", help="send a PR no run is working on back to a fix worker with your review as its next round, or with your "
                       "findings added to a round no fix answered yet: every finding must be fixed, and a re-review follows")
    s.add_argument("slug")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("-m", "--message", action="append", help="one finding; repeat for more")
    g.add_argument("--file", help="the findings, one list item each")
    s.set_defaults(fn=cmd_rework)

    s = sub.add_parser("claims", help="every task in progress on main with the run that has it and whether anyone works on it: "
                       "running, orphaned (with why, its PR, the question it waits on and the command that takes it on), "
                       "unknown (a run on another machine), outside a run")
    s.add_argument("--orphaned", action="store_true", help="only the orphaned ones")
    s.add_argument("--json", action="store_true", help="print [{slug, run, host, verdict, why, pr, question, next}]")
    s.set_defaults(fn=cmd_claims)

    s = sub.add_parser("report", help="the end-of-run report (while running: as things stand)")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("wait", help=f"block until the run needs someone, print what and the command to run next; exits {WAIT_NEEDS_YOU} when "
                       f"something needs you, {WAIT_DRIVER_GONE} when the driver stopped without ending the run, {WAIT_ENDED} when the run ended")
    s.add_argument("--run", metavar="NAME", help=run_help)
    s.add_argument("--since", type=float, metavar="TIME", help="report what happened after this time (default: now, and what blocks the run if it is blocked); "
                   "each wait prints the value for the next one")
    s.set_defaults(fn=cmd_wait)

    args = p.parse_args()
    try:
        code = args.fn(args)
        if code:
            sys.exit(code)
    except Error as e:
        sys.exit(f"sdd orchestrate: {e}")


if __name__ == "__main__":
    main()
