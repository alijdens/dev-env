"""What `sdd` commands do, as functions over a `Project` or its `Snapshot` (and the code's repo or the host where they need
them) that return data: no argument parsing, printing, exit codes or implicit working directory, which are `sdd.cli`'s
(adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin)."""
from .briefs import Brief, Checks, Show, brief, brief_costs, brief_parts, checks, cost, format_checks, format_show, show
from .queries import (Docs, Questions, Ready, Records, Stale, areas, blockers, changes, context, doc, escalations, ideas, list_tasks, questions,
                      ready, records, render, root, stale)
from .review import review_round
from .settings import config
from .validation import Validation, validate

__all__ = ["Brief", "Checks", "Docs", "Questions", "Ready", "Records", "Show", "Stale", "Validation", "areas", "blockers", "brief", "brief_costs",
           "brief_parts", "changes", "checks", "config", "context", "cost", "doc", "escalations", "format_checks", "format_show", "ideas",
           "list_tasks", "questions", "ready", "records", "render", "review_round", "root", "show", "stale", "validate"]
