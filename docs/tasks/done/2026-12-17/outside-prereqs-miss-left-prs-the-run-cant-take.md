---
title: A start or add accepts a task behind a prerequisite an ended run left whose PR the run can't take on
areas: [sdd/orchestrate]
after: [run-refuses-outside-prereqs]
arch: []
rules: []
spec: [sdd-orchestrate]
claimed: 2026-12-17T06:35:38-03:00 axel.lijdens@gmail.com 83818e run=axel-Precision-5570:all
---

## Goal

The check of prerequisites outside the run (`run-refuses-outside-prereqs`) counts a prerequisite an ended run here left in progress as the run's to take on, without asking whether it can: when that PR's lock is another machine's run's, or the task has no single open PR, the run never takes it, and the task given waits behind it until the end report says so. A start or an add of such a task now fails in the user's terminal, like one behind any other prerequisite in progress elsewhere.

Found on 2026-12-10, fixing round 3 of PR #73, probed with a temporary test: `a` held on a question by run `first`, which ended; the question answered; the lock of `a`'s PR pushed as `elsewhere:far`; `b` after `a`.

```
$ sdd orchestrate start --target b          # accepted
$ sdd orchestrate add b a --run r           # accepted; the driver later says it can't take a's PR on
```

## Acceptance criteria

- A prerequisite in progress that an ended run here left (`holder` finds it, not going) is outside the run when the run couldn't take its PR on: it has no single open PR, or its lock is held by a run that isn't this one and that `lock_left` doesn't call gone. When the remote can't tell, it isn't outside.
- This holds for `start` (slugs, targets, a stored scope) and for `add`, also when the prerequisite is given in the same command.
- Its line in the error says who holds the lock, or that it has no open PR, and offers waiting or `--allow-outside-prereqs`, never "name it" or `--target`.
- Tests: a start with a target, and an add with the prerequisite in the same command, are refused for a prerequisite an ended run left whose lock another machine's run holds; both are accepted once the lock is gone.

## Notes

- `left_to_others` (`ai-workflow/features/sdd/bin/sdd-orchestrate`) returns false for any task an ended run left. `lock_open` reads a lock as `take_owner` would take it, without taking it; `refuse_outside_prereqs_of_add` already uses it, with `host pr-find`, for the in-progress tasks an add gives.
- `held_outside` says "this run takes its PR on" for such a task unless the run's `cant_take` has it, which a start's check runs too early to have.
- The check costs a `pr-find` and a fetch of the lock per such prerequisite, in the user's terminal.
