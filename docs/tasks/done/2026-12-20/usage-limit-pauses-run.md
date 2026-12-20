---
title: An account's usage limit drops every task in flight instead of pausing the run until it resets
areas: [sdd/orchestrate]
after: []
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-20T17:00:58-03:00 axel.lijdens@gmail.com c913c7 run=axel-Precision-5570:all-2
---

## Goal

When the account the agents run on reaches its usage limit, every agent ends at once, and so does any agent started before the limit resets. The driver takes each for a failed agent ("ended without a usable report"), tries the step again within seconds, hits the same limit and drops the task. So the limit drops everything in flight, and the run sits blocked past the reset, when it could go on by itself. The limit says nothing about the task: like a remote out of reach, it should make the run wait, and go on with the same steps once it clears.

Found on 2026-12-19 in the S.H.I.T. repo, run `reading-writing-feedback` (`--merge all --approve no --concurrency 3`): between 20:24 and 20:32 two workers and a reviewer ended on the weekly limit, their second attempts ended on it seconds after starting, and the three tasks were dropped. The run stayed blocked through the reset at 3:00, alerting every 30 minutes that its tasks were dropped, with the limit never named, until the user came back the next day; two of the tasks could then only return through `sdd release` (`dropped-task-retaken-without-release`).

## Acceptance criteria

- An agent of any role (worker, review, fix, judge, triage) whose session ended on the account's usage limit, without having done its step, doesn't count as a failed attempt and never drops its task. Its step stays to be run again, with the same prompt and the lines it carried, in the same worktree. The new agent is told the first one was cut short by the usage limit and, for a worker or a fix, what it left there (`second_attempt`'s lines).
- While the limit holds, the run starts no agent: no second try, no next step, no new pick. Agents still running go on, and so does what needs no agent (refreshes, merges asked for). Every task in flight waits, whichever agent hit the limit.
- The run goes on by itself: at the reset time the agent's log gives, or an hour after the last try when that comes first or no time is given (the user may raise the limit, and a reset may be late), it starts one waiting step. If that one ends on the limit too, the run waits again, with no cap on the tries; otherwise the limit is over, and the rest start.
- The user gets one ping when the wait starts, however many agents hit the limit: the limit's message, the tasks that wait, when the run tries again, and that it goes on by itself. A notice says when it does, and after how long. The tries in between add no notice.
- `status`, its `--json` and the progress page say the run waits on the usage limit and until when. A run waiting on it isn't reported as blocked, and posts no "still blocked" alert for it.
- A driver restarted while the run waits keeps waiting, and one that finds an agent that ended on the limit while it was down treats it the same.
- Any other API error keeps counting as a failed attempt, and so does a report that only mentions a limit: the limit is read from the session's final event, not from its text.
- `orchestrating.md`, "Limits", and the spec's "Limits" say it, next to the remote out of reach.
- Tests, with the fake runner:
  - with two tasks in flight, both agents end on the limit: no task is dropped, no attempt counted, one ping, and no agent starts before the reset time; after it, one step starts, then the other, and both tasks go on to their PRs;
  - a try that hits the limit again waits again, more than `ATTEMPTS` and `UNREACHABLE_REDOS` times;
  - a limit with no reset time is tried again after an hour;
  - a triage agent that ends on the limit doesn't drop its task;
  - an agent that did its step before its session hit the limit is taken as having done it;
  - `ClaudeRunner` reads the limit and its reset time from a log with the events below, and no limit from one whose final event is another error.

## Notes

- The end of a limited agent's `stream-json` log (Claude Code, 2026-12-19, seen in the first and second attempts alike), trimmed to what matters:

```
{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":1797746400,"rateLimitType":"seven_day",...}}
{"type":"result","subtype":"success","is_error":true,"api_error_status":429,"api_error":"usage_limit_reached","terminal_reason":"api_error","result":"You've hit your weekly limit · resets 3am (America/Argentina/Buenos_Aires)",...}
```

  `subtype` is `success`, so it doesn't tell. `resetsAt` is in epoch seconds.
- The code is in `ai-workflow/features/sdd/lib/sdd/orchestrate.py`. `final_result` keeps only the final event's `result` text, so `reap` finds no report key in it and calls `failed_attempt`, which drops the task at `ATTEMPTS`, and a triage's at once. Reading the limit from the log belongs in `ClaudeRunner`, next to `result`, so the driver doesn't learn one tool's log format; the fake runners of `test_orchestrate.py` and `test_orchestrate_dst.py` need the same method.
- `agent_unreachable` is the pattern: it keeps the step as `t["redo"]` and lets `advance` run it again, and `tick` starts nothing while `run["unreachable"]` is set. The differences: the limit stops only agents, the wait ends by time and not by a fetch, and no count ends it. `advance` pops `redo`; `unapplied` reads it for a run that takes the PR on.
- The wait is for the whole run, whatever model hit the limit: only an account-wide one (`seven_day`) has been seen.
