---
title: Starting an ended run again over the PRs it left forgets them, so no run takes them on
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-16T22:41:23-03:00 axel.lijdens@gmail.com 67f84d run=axel-Precision-5570:all
---

## Goal

A run stopped with `sdd orchestrate stop` leaves the tasks whose PRs are open, with no agent on them, to the user ("the run stopped before this task's next step"). Starting that run again by name, naming those tasks, should take their PRs on: they are its own, its claims and locks name it. Instead the new start forgets them, and every run then refuses them. The PRs sit unreviewed, and only a hand review gets them going.

Found on 2026-12-11 in the S.H.I.T. repo (`alijdens/shit`), run `all-10`, with PRs #846 and #848:

```
$ sdd orchestrate stop --run all-10            # while two workers were on the tasks
  -> relay-connections-per-ip-test-flaky  #846  user: the run stopped before this task's next step
  -> review-comments-open-thread-flaky    #848  user: the run stopped before this task's next step
$ sdd orchestrate start --detach --run finish-10 ... offline-banner-short relay-connections-per-ip-test-flaky review-comments-open-thread-flaky
  -> relay-connections-per-ip-test-flaky: it is in-progress, claimed by run all-10 (ended, after it left it to you): this run leaves it to whoever has it
$ sdd orchestrate start --detach --run all-10 --concurrency 2 --merge all --approve no relay-connections-per-ip-test-flaky review-comments-open-thread-flaky --review-area none
  starting ended run all-10 again with its earlier settings, but for what --merge, --approve, --concurrency, --review-area, the tasks given replaced: ... over 2 tasks
  -> relay-connections-per-ip-test-flaky, review-comments-open-thread-flaky never started: it is in-progress, claimed by run all-10, which has no state on this machine: this run leaves it to whoever has it
```

The new start's `run.json` held only `offline-banner-short`, which all-10 had left held on a question and which wasn't named. The two named tasks were in neither `tasks` nor `left`.

## Acceptance criteria

- Starting an ended run again takes on the PRs of the tasks it names that the ended run left to the user (`final` state `user`), when their lock and claim name this run and the PR is open. It takes them on as it would after `rework`: review first, then the merge policy.
- A task the earlier start left to the user that the new start doesn't name stays the user's, as today. A task it left held on a question is still carried, as today.
- The "no state on this machine" verdict isn't given for a run whose state exists and whose earlier start had the task: the end report and `held_outside` name what the earlier start did with it.
- Tests:
  - a run stopped with two PRs in flight, started again naming them, takes both on;
  - started again naming neither, it leaves both to the user;
  - another run naming them: out of this task's scope; `stopped-run-leaves-tasks-to-take-on` makes any run take a stopped task on.

## Notes

- `finish_if_done` (`ai-workflow/features/sdd/bin/sdd-orchestrate`) finalizes the tasks with no agent as `user` when the run is stopping. `left_unfinished` carries only tasks without `final`, plus `take_on`. So a restart passes none of those to `start`, which sets `tasks` to `{}`. `claim_verdict` then reads the new `run.json`, finds neither a task nor a `left` entry, and answers `NO_STATE`.
- `rework <slug> -m` adds a left PR to `take_on`. Whether the restart should do the same for the tasks it names, or carry every `user`-final task into `left`, is the implementer's choice, as long as the criteria hold.
- Related but not this bug: whether a stop without `--now` should let in-flight tasks run to review and merge, not just their running agents. The help (`stop [--now]`) doesn't say, and the user expected the former.
