# Plan: a run takes on only the PRs it was started for, one run at a time

## Goal

A PR that waits for the user (held on a question, left to them, sent back with `sdd orchestrate rework`) is taken on again only by a run the user started for that task, and by one run at a time.

The merge policy is the user's decision for the tasks they start a run on. A run that takes on a PR outside its tasks merges it under a policy nobody chose for it: on turnos (2026-11-27), `build-units` (`--merge all`, 30 named tasks) merged #1885 and #1912, which belong to the target of `web-landing-review-17` (`--merge none`). And two runs that both take one PR on run two fix workers in one worktree.

Runs coordinate only through what is pushed (`decisions/2026-11-25-runs-share-a-repo-through-git.md`). Nothing below adds a local file, a pid check or a worktree check between runs.

## Outer shape

### Scope

A run takes on a PR it didn't pick (an answered hold at its start, a rework request at any refresh) only when the task is in its set:

- with targets: the task is in the closure of one of them (`sdd ready --for <target>`, which includes in-progress tasks);
- without: the task is in `allowed`: the tasks named at start, or, for a run over everything, the `todo`/`tech-debt`/`bug` tasks on main at its start, plus splits.

A run over everything therefore takes on no PR another run started (decision 2). A request no going run covers stays on the remote until a run that covers it refreshes.

### One lock per task

`refs/sdd/owner/<slug>`, pushed without force, replaces `refs/sdd/resume/<slug>/<question|rework-N>`. A run holds it while it works on the task's open PR and releases it whenever it stops working on it:

```mermaid
stateDiagram-v2
    [*] --> Free
    Free --> Held: worker reports pr= / an answered hold or a rework is taken on
    Held --> Free: PR held on a question
    Held --> Free: task ends (merged, left to the user, dropped, taken)
    Held --> Held: another run's push is refused
```

Taking a PR on needs the lock free, whatever the reason, so an answered hold and a rework of one PR can't both win. Holding it from the worker's `pr=` on also covers a rework posted on another machine while a run is working on the PR, which `cmd_rework`'s local check can't see.

The new namespace avoids a git D/F conflict: `refs/sdd/resume/<slug>` can't be created while a `refs/sdd/resume/<slug>/<q>` from an older driver exists.

### Policy

The run that takes a PR on applies its own `--merge` and `--approve`, as today. With the scope check, that is a policy the user gave a run for that task (decision 1).

### `rework` says who takes it on

```text
posted your round 9 review on PR #1885 (comment 123); run web-landing-review-17 takes it on at its next refresh
posted your round 9 review on PR #1885 (comment 123); no going run covers web-legal-pages (build-units doesn't): `sdd orchestrate start --detach web-legal-pages` takes it on
posted your round 9 review on PR #1885 (comment 123); run build-units on <host> is working on PR #1885 and takes your review on; if that run is gone, `git push origin :refs/sdd/owner/web-legal-pages` frees it
```

## Deeper details

### Scope check

```python
def covers(self, slug):
    """Whether this run may take on a PR of the task that it didn't pick."""
    if self.run["targets"]:
        return any(slug in self.closure(t) for t in self.run["targets"])  # a reached target's closure is empty
    return slug in (self.run["allowed"] or [])
```

- `take_reworks`: `if not self.covers(slug): continue` right after the in-flight-here branch, before `pr-find`. The request isn't deleted.
- `adopt_answered_holds`: the same check before `pr-find`.
- `check_task_on_main` needs none: its held tasks are the run's own.
- `closure` is one `sdd ready --for` per target; cache it for the refresh (`self.closures = {}` reset at the top of `refresh`, filled by `covers`), since `take_reworks` can call it once per request.

### The lock

```python
@staticmethod
def owner_ref(slug):
    return f"refs/sdd/owner/{slug}"

def take_owner(self, slug, why):            # was take_resume(slug, q)
    # commit message: f"{mine} takes {slug} on: {why} ({uuid})"; "already mine" is still the `{mine} ` prefix

def release_owner(self, t):
    if t.get("owner_ref"):
        r = git(self.orch, "push", "-q", REMOTE, f":{t['owner_ref']}", check=False)
        if r.returncode == 0 or "remote ref does not exist" in r.stderr:
            t["owner_ref"] = None  # else `refresh` tries again for held and ended tasks
```

- A target removed on main covers nothing (`covers` skips targets not in `self.list`, `run_covers` treats a failed `sdd ready --for` as an empty closure): `check_targets` pauses it, and `sdd ready --for` on it fails.

- The task field `resume_ref` becomes `owner_ref`. It is set only after `take_owner` returned True: `release_owner` deletes whatever it names, and deleting another run's lock would hand that run's PR to a third.
- `advance`, before anything else for a task with a `pr` and no `owner_ref`: `take_owner(slug, f"PR #{pr}")`. True sets the field; False keeps the task waiting with a blocking notice naming the holder and the command that frees the lock, trying again at each refresh (the lock is most likely left by a run that's gone, which only the user can tell); None waits for the next pass. Doing it in `advance` covers the first `pr=`, a retry after the remote was out of reach, and tasks of runs that were in flight when the driver was upgraded.
- `hold` calls `release_owner` once the question is shipped: while held, no run works on the PR, and whichever takes it on once it's answered takes the lock.
- `finalize` calls `release_owner` instead of its inline delete. It also deletes a legacy `resume_ref` still in a task's state, so runs in flight across the upgrade leave no `refs/sdd/resume/*` behind.
- `check_task_on_main` (own held task answered): `take_owner(slug, f"held on {q}, now answered")`.
- `adopt_answered_holds` / `take_reworks`: `take_owner(slug, f"held on {q}, now answered")` / `take_owner(slug, f"your round {rnd} review")`.
- `take_on_pr(slug, pr, why)` loses its `lock` argument and sets `owner_ref = self.owner_ref(slug)`.

### `cmd_rework`

After pushing the request, for each going run on this machine (`unfinished_states` with a live pid):

- covered when its `targets` are set and the slug is in `sdd --main ready --for <target> --json`'s `closure` for one of them, or the slug is in its `allowed`;
- the lock holder, when `refs/sdd/owner/<slug>` exists on the remote: fetch that commit without writing `FETCH_HEAD` in the user's checkout (`git fetch --no-write-fetch-head`) and read the run from its message.

The message is then one of the three above: the holder when there is one, else the covering runs, else none, with the start command. The existing refusal for a task in flight in a local run stays.

### Tests

New, in `tests/test_orchestrate.py`:

- `test_a_run_leaves_a_sent_back_pr_of_a_task_outside_its_set_to_a_run_that_has_it`: run `one` over `b` with `--merge all`, task `a` left to the user by an earlier run; a rework request on `a`; `one`'s refresh leaves the request on the remote and starts no fix worker; run `two` over `a` takes it on. Probe: remove the `covers` check in `take_reworks`.
- `test_a_run_takes_on_a_sent_back_pr_of_a_task_its_target_waits_on`: the closure branch of `covers`.
- `test_a_run_over_everything_leaves_an_answered_hold_of_another_runs_task`: probe the `covers` check in `adopt_answered_holds`.
- `test_an_answered_hold_and_a_rework_of_one_pr_go_to_one_run`: the turnos sequence; one fix worker in total. Probe: key the lock by reason again.
- `test_a_run_working_on_a_pr_holds_its_lock_until_it_holds_the_pr_or_the_task_ends`: the lock is on the remote after `pr=`, gone after a hold, back after the answer, gone after the merge; another run's `take_owner` is refused while it's there.
- `cmd_rework`'s three messages, in `test_the_users_review_sends_a_pr_left_to_them_back_through_a_fix_and_a_re_review`.

Changed:

- `test_of_two_runs_only_the_first_to_push_the_resume_lock_takes_an_answered_hold_on`: asserts `owner_ref == "refs/sdd/owner/a"`.
- `test_a_restarted_run_finds_the_resume_lock_it_pushed_is_its_own`: `take_owner("a", ...)`.
- `test_a_pr_left_to_the_user_that_the_same_run_takes_on_again_...`: `take_on_pr` without `lock`.
- `test_the_users_review_sends_...`: its second run (`world.driver("two", merge="none")`, over everything) no longer takes `a` on; it names `a` (`slugs=["a"]`).

### Docs and records

- `docs/orchestrating.md`: "Sending a PR back" (line 28), who takes the request on; "Held PRs" step 3 (line 72), the per-task lock; "Several runs" (line 93), a held PR belongs to the run holding its lock, and a run takes on only PRs of its own tasks.
- `skills/sdd-orchestrate/SKILL.md` line 23: "whichever run takes it" becomes "a run started for that task takes it on".
- `decisions/2026-11-25-runs-share-a-repo-through-git.md` line 12: restated in place for the per-task lock and the scope rule. An accepted record is edited in place only when the user agrees (`decisions/2026-11-15-no-exceptions-records-edited-in-place.md`).

## Decisions

The user took the recommendation on each of these.

1. **Policy of a PR taken on from another run.** The taker's own policy, as planned. Alternatives: a run never merges a PR it didn't pick (in `approve`, hand it to the user instead of queueing it; small, but a run started for that task with `--merge all` then won't merge it either); or the stricter of both, which needs the earlier run's policy pushed somewhere (a driver-posted PR marker), since the earlier run may be on another machine or gone.
2. **A run over everything and other runs' PRs.** It takes none on; the user names the task or targets it. Rejected: count the in-progress tasks on main at its start as in its set, which brings back a `--merge all` run over everything merging a PR a `--merge none` run held.
3. **The ADR** is edited in place, with the user's agreement.
