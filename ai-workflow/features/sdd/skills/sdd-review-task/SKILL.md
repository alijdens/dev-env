---
name: sdd-review-task
description: >-
  Reviews a PR or branch implementing a task from the project's task workflow backlog, against its task, ADRs, business rules and testing standards.
  Use when asked to review a task's PR or implementation in a project that uses the task workflow.
---

# Reviewing a Task

Read and follow, in order:

1. [overview.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/overview.md): the `sdd` CLI, modes and layout.
2. [reviewing.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/reviewing.md): what to check and how to report it.

A re-review, a round after fixes, reads [role-rereview.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/role-rereview.md) instead of both. In an orchestrated run, the prompt names the role file to read in place of this list.

Don't load the planning docs.

If `sdd root` fails, the project doesn't use the task workflow: say so and stop, or offer an ordinary code review instead.
