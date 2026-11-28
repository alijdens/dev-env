# Tasks that would step on each other are ordered by the plan, not held apart by the driver

## Intent

Prevent rework from parallel tasks that conflict. The user: "If two tasks are not depending on each other then they should run. If they significantly step on each other's toes then they should be dependent. So, it's a planning thing rather than a driver thing", and "if one task at a time is the way, then the graph should be a list."

## Decision

- The driver starts every task whose prerequisites are done, up to the run's concurrency. Sharing a spec doesn't hold a task back.
- Planning decides overlap when it sets dependencies. Two tasks that would significantly overlap (the same files or code, one building on the shape the other gives it) get an `after:` between them, even when neither needs the other's code to start.
- A feature that has to go one task at a time is planned as a chain: its graph is a list.

## Alternatives considered

- **The driver holds apart tasks that change one spec** (what it was). Every task of a feature links its feature spec with `spec:`, so a whole feature ran one task at a time whatever the concurrency, and the plan's graph said nothing about it.
- **A narrower heuristic in the driver** (shared component specs only, or files the tasks name). Still a guess at overlap from links made for another purpose, which the planner, who knows what each task changes, can state outright.

## Consequences

- A shared spec alone no longer serializes. Two parallel tasks that both update a spec's text may conflict there; such conflicts in docs are expected to be small and are resolved when the later PR merges main in.
- An overlap the plan missed shows up as a conflict between branches (the driver's notice) or in the later PR's merge, and costs a fix round, not a held task.
- Planning gains a judgement per pair of related tasks, and an edge it adds for overlap reduces parallelism like any other.
