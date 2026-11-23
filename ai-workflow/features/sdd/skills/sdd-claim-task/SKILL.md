---
name: sdd-claim-task
description: >-
  Claims a task from the project's task workflow backlog and implements it, or opens its PR.
  Use when asked to claim, work on, start, or create a PR for a task.
---

# Working on a Task

Read and follow, in order:

1. [overview.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/overview.md): the `sdd` CLI, modes and layout.
2. [working.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/working.md): what each request implies, and the steps.

A fix round on an open PR reads [role-fix.md]({{AI_WORKFLOW_DOCS_DIR}}/sdd/role-fix.md) instead of both. In an orchestrated run, the prompt names the role file to read in place of this list.

Don't load the planning docs unless the task needs re-planning.

If `sdd root` fails, the project doesn't use the task workflow: say so and stop. Don't set it up or fall back to an ordinary branch-and-implement flow under this skill.
