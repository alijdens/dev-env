---
title: Planning in the task workflow
areas: [sdd/planning]
arch: []
rules: [2026-11-15-agents-read-as-little-as-their-step-needs, 2026-10-31-the-user-owns-the-decisions]
---

# Planning in the task workflow

## Summary

Planning turns a feature into tasks a worker can build from what each task links: acceptance criteria, the records and specs it needs (whole when it changes them, a Summary when it only uses them), the review checks of what it links, and dependencies that also order tasks that would step on each other. Before a plan ships, a fresh agent dry-runs its tasks. The how-to is `planning.md`; this spec keeps why.

## What a task links is what it reads

A task links a spec it changes with `spec:` and gets all of it, and a component it only relies on with `uses:` and gets its Summary. A doc is split when most tasks that load it need only part of it, along who reads it (by area, by using versus changing); `sdd cost` ranks docs by size times the live tasks loading them. A long doc few tasks load is left alone.

Why: see `2026-11-15-agents-read-as-little-as-their-step-needs`. Rejected: a size limit per file, which splits docs nobody loads and leaves a short record that sixty tasks load; letting the worker open what it wants, after which nothing says what a task depends on and reviewers can't tell what the worker knew.

## A check is a test not yet written

`sdd brief` carries the review checks of the records and specs the task links, none by area. The worker adds those of the areas its diff touches (`sdd checks --area`) before running its checks, and the reviewer picks the areas itself. What a test can hold is an acceptance criterion of the task that builds it, and the suite keeps it from then on; a standing check is for what only a reader can judge. A check that applied from a record the task didn't link is a planning finding, a missing link.

Why: the user: "Review checks could be part of the tasks so the spec remains light? They should probably be tests later." In five real briefs (2026-11-15), checks were 40% of the bytes and 7% of their bullets applied, since a task got every check in every area of every record it linked. Once narrowed, area checks only the reviewer ran cost fix rounds: two PRs changed what an assistant shows without linking the rule requiring real-model evals for it, and one ran a migration without the deploy ADR's timing check (2026-11-18). The wide listing had also been covering for tasks that didn't link what governs them, which the dry run now catches. Rejected: checks only in the task that introduced them, which the next task in the area wouldn't see.

## A plan's tasks are dry-run before it ships

A sub-agent that wasn't in the planning session gets only a task's brief and the code, works out how it would build and test each criterion without writing code, and reports what it needed that the brief didn't say, what it never used, and what contradicts the code. An undecided design choice goes back to the user and into the task; an unused part is a link to drop. It costs one sub-agent per task, so it is for the tasks others wait on first.

Why: the five tasks dry-run (2026-11-15) had all been planned and read, and each still had a choice nobody had made, such as a response type returned by four operations where the task named two, or an alert text the alert model can't produce. Found while implementing, each would be a question holding a PR or a guess a review has to catch. The same run is how a change to the workflow is measured.

## The plan orders tasks that would step on each other

The driver starts every task whose prerequisites are done, up to the run's concurrency. Planning decides overlap: two tasks that would significantly overlap (the same files or code, one building on the shape the other gives it) get an `after:` between them even when neither needs the other's code. A feature that must go one task at a time is a chain.

Why: the user: "If two tasks are not depending on each other then they should run. If they significantly step on each other's toes then they should be dependent. So, it's a planning thing rather than a driver thing", and "if one task at a time is the way, then the graph should be a list." The driver used to hold apart tasks changing one spec, and since every task of a feature links its feature spec, whole features ran one task at a time whatever the concurrency. An overlap the plan missed shows up as a conflict between branches and costs a fix round, not a held task.

## What an agent can't do alone is marked

A task that needs a credential, the user's go-ahead for a live run or access to an external system says so in `needs:`; orchestrated runs skip it unless named. A task agents can build but whose PR the user reviews themselves says so in `user-review:`, with what the user checks; the planner proposes it with its reason and sets it only once the user agrees. An ordering requirement is an `after:`, not a sentence.

Why: in a day-long run (2026-10-31), such a task sat in `sdd ready` like any other, and an ordering requirement lived in a sentence instead of `after:`, where nothing enforced it. `needs` keeps agents from starting a task, which is too much where only the result needs the user: work they asked to review, or that agents can't verify (rule `2026-12-09-user-review-only-where-needed`). Each such task holds an autonomous run until the user looks at it, so the rule keeps it to those two cases, not to risky work agents can test. Rejected: review areas alone, a standing preference per area, which can't single out one task.
