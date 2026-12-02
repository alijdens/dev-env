<!-- sdd:start -->
## Task workflow

This project tracks architecture decisions, business rules and tasks with the `sdd` CLI. The CLI and the agent skills it relies on (`sdd-planning`, `sdd-claim-task`, `sdd-review-task`, `sdd-orchestrate`) are installed from https://github.com/alijdens/dev-env (`ai-workflow/install.sh`).

sdd: docs
sdd-host: github
sdd-merge: squash

When planning a feature, use the `sdd-planning` skill. When working on or claiming a task, use the `sdd-claim-task` skill. When reviewing a task's PR, use the `sdd-review-task` skill. When orchestrating tasks with sub-agents, use the `sdd-orchestrate` skill. To write or revise the project's goal or principles docs, use the `sdd-setup-task-workflow` skill. An idea to plan later rather than now is recorded with `sdd idea <slug> --title "..." --areas <area>... [--after <task>...]`, filling in its Idea and Context sections so it stands alone; planning sessions pick it up from there. Code whose shape follows from an ADR or a business rule cites it in a comment (`adr: <name>`, `rule: <name>`).

`docs/goal.md` and `docs/principles.md`, when present, say what the project is for and the rules every change must respect: read them before planning or reviewing, and treat them as the context every task belongs to. `sdd checks --task <slug>` prints the project-specific review checks of the records and specs a task links.
<!-- sdd:end -->
