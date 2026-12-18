"""What `sdd` commands do, as functions over a `Project` or its `Snapshot` (and the code's repo or the host where they need
them) that return data: no argument parsing, printing, exit codes or implicit working directory, which are `sdd.cli`'s
(adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin)."""
from .briefs import Brief, Checks, Show, brief, brief_costs, brief_parts, checks, cost, format_checks, format_show, show
from .claims import done, release, ship, start, start_branch
from .common import Outcome
from .hosting import HOST_VERBS, Hosted, host
from .queries import (Docs, Questions, Ready, Records, Stale, areas, blockers, changes, context, doc, escalations, ideas, list_tasks, questions,
                      ready, records, render, root, stale)
from .planning import CLEAR, accept, create_record, link, retire, set_fields, spec, unlink
from .review import review_round
from .settings import config
from .setup import init
from .tasks import answer, ask, close_idea, defer, dep, escalate, idea, new, rm
from .validation import Validation, validate

__all__ = ["CLEAR", "HOST_VERBS", "Brief", "Checks", "Docs", "Hosted", "Outcome", "Questions", "Ready", "Records", "Show", "Stale", "Validation",
           "accept", "answer", "areas", "ask", "blockers", "brief", "brief_costs", "brief_parts", "changes", "checks", "close_idea", "config",
           "context", "cost", "create_record", "defer", "dep", "doc", "done", "escalate", "escalations", "format_checks", "format_show", "host",
           "idea", "ideas", "init", "link", "list_tasks", "new", "questions", "ready", "records", "release", "render", "retire", "review_round",
           "rm", "root", "set_fields", "ship", "show", "spec", "stale", "start", "start_branch", "unlink", "validate"]
