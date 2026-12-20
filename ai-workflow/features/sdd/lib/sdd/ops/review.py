"""Review and decision markers on a task's PR, and what the orchestrator does next from them."""
import contextlib
import os
import re
from collections import namedtuple

from ..errors import Error
from ..ports import VcsError
from .common import HERE, REMOTE, default_branch

Marker = namedtuple("Marker", "kind id body fields")
MARKER_LINE_RE = re.compile(r"^<!--\s*(sdd-review|sdd-decisions)\s+(.*?)\s*-->$")
# A review past this many rounds without approval goes to the user; from `STRONGER_FROM` on, agents run on the stronger model.
ROUND_CAP = 5
STRONGER_FROM = 4
RISKS = ("low", "medium", "high", "critical")
# Lows aren't worth a review round of their own, but a fix of them that grows past this is no longer small enough to land unreviewed.
FINAL_FIX_LINES = 20
ROUND_KEYS = ("round", "next", "agent", "model", "escalate", "risk", "areas", "reviews", "decisions", "range", "unreviewed", "commit", "rules")


def pr_number(text):
    """A PR's number from its URL or from the number itself: the last number in it."""
    m = re.search(r"(\d+)\D*$", str(text).strip())
    if not m:
        raise Error(f"no PR number in {text!r}")
    return int(m.group(1))


def find_pr(host, slug):
    """The number of the open PR whose head branch is `slug`."""
    numbers = host.pr_find(slug)
    if len(numbers) != 1:
        raise Error(f"no open PR with head branch {slug}" if not numbers else f"several open PRs have head branch {slug}: " + ", ".join(f"#{n}" for n in numbers))
    return numbers[0]


def pr_markers(host, number):
    """The PR's comments whose first line is an sdd-review or sdd-decisions marker, oldest first."""
    markers = []
    for c in host.comment_list(number):
        body = c["body"]
        m = MARKER_LINE_RE.match(body.split("\n", 1)[0].strip())
        if m:
            markers.append(Marker(m.group(1), c["id"], body, dict(kv.split("=", 1) for kv in m.group(2).split() if "=" in kv)))
    return markers


def marker_field(m, key):
    value = m.fields.get(key)
    if not value:
        raise Error(f"comment {m.id}: the {m.kind} marker has no {key}=")
    return value


def marker_round(m):
    value = marker_field(m, "round")
    if not value.isdigit():
        raise Error(f"comment {m.id}: the {m.kind} marker's round={value} isn't a number")
    return int(value)


def review_counts(m):
    """(critical, high, medium, low) of a review marker."""
    raw = m.fields.get("findings")
    if raw is None:
        raise Error(f"comment {m.id}: the sdd-review marker has no findings= (a review posted before `sdd round` counted them)")
    counts = raw.split("/")
    if len(counts) != 4 or not all(c.isdigit() for c in counts):
        raise Error(f"comment {m.id}: the sdd-review marker's findings={raw} must be <critical>/<high>/<medium>/<low>")
    return tuple(map(int, counts))


def decided_review(markers, decisions):
    """The review a decisions marker answers: the one it names, else the latest of its round."""
    reviews = [m for m in markers if m.kind == "sdd-review"]
    named = [m for m in reviews if str(m.id) == decisions.fields.get("review")]
    found = named or [m for m in reviews if marker_round(m) == marker_round(decisions)]
    if not found:
        raise Error(f"comment {decisions.id}: no sdd-review comment for the sdd-decisions marker's round {marker_round(decisions)}")
    return found[-1]


def fixes_range(markers):
    """`<commit the review names>..<commit the decisions name>` when the latest marker is a decisions one, else None."""
    if not markers or markers[-1].kind != "sdd-decisions":
        return None
    return f"{marker_field(decided_review(markers, markers[-1]), 'commit')}..{marker_field(markers[-1], 'commit')}"


def small_final_fix(repo, review, decisions):
    """Whether a final fix lands without a re-review: it left no low unfixed, changed something, adds no file and changes at most
    `FINAL_FIX_LINES` lines, leaving out the files `.gitattributes` marks `linguist-generated` (a regenerated catalog is the checks'
    work, not the fix's). Anything it can't tell goes to a re-review."""
    if decisions.fields.get("unfixed") != "0":
        return False
    base, head = marker_field(review, "commit"), marker_field(decisions, "commit")
    missing = [c for c in (base, head) if not repo.cat_file_exists(f"{c}^{{commit}}")]
    if missing:
        with contextlib.suppress(VcsError):  # a commit still missing fails the ancestry check below
            repo.fetch(REMOTE, *missing)
    if not repo.merge_base_is_ancestor(base, head):
        return False  # a rewritten branch, or a commit out of reach: what the fix changed can't be told from the rest
    counts, new, main = [], set(), None
    for commit in repo.rev_list(f"{base}..{head}", first_parent=True):
        parents = repo.parents(commit)
        if len(parents) > 1:
            # Merging main in brings main's changes, not the fix's, but only when it is main that is merged and git merges it to
            # the same tree on its own: another branch merged, or a conflict resolved by hand (even by taking one side), is the fix's.
            main = main or f"{REMOTE}/{default_branch(repo)}"
            if len(parents) != 2 or not repo.merge_base_is_ancestor(parents[1], main):
                return False
            tree, conflicts = repo.merge_tree(*parents)
            if conflicts or tree != repo.rev_parse(f"{commit}^{{tree}}"):
                return False
            continue
        counts += repo.diff_numstat(parents[0], commit)
        new |= set(repo.diff_names(parents[0], commit, added=True))
    if not counts:
        return False
    # The reviewed commit's attributes: a fix can't take its own lines out of the count by marking them generated.
    attrs = repo.check_attr("linguist-generated", {path for _, _, path in counts}, source=base)
    if attrs is None:
        return False
    generated = {path for path, value in attrs.items() if value in ("set", "true")}
    counted = [(a, d) for a, d, path in counts if path not in generated]
    if new - generated or not all(a.isdigit() and d.isdigit() for a, d in counted):  # a binary file counts as "-"
        return False
    return sum(int(a) + int(d) for a, d in counted) <= FINAL_FIX_LINES


def pushed_since(code_repo, pushes, slug, approved):
    """The branch's head when every commit it has past `approved`, main's apart, is one of `pushes`, the run's own."""
    head = code_repo.rev_parse(f"{REMOTE}/{slug}", check=False)
    approved = code_repo.rev_parse(f"{approved}^{{commit}}", check=False)
    if not head or not approved or not code_repo.merge_base_is_ancestor(approved, head):
        return None
    new = code_repo.log(head, exclude=(approved, f"{REMOTE}/{default_branch(code_repo)}"))
    return head if new and set(new) <= set(pushes) else None


def review_round(proj, code_repo, host, slug, pr=None, pushes=None):
    """What the orchestrator does next on a task's PR, from the review and decisions markers, and from `pushes`, what its
    agents pushed (`pushed_since`): {pr, and those of `ROUND_KEYS` that apply}. Named so it doesn't shadow the builtin `round`."""
    t = proj.get(slug)
    number = pr if pr is not None else find_pr(host, slug)
    markers = pr_markers(host, number)
    for m in markers:
        if m.kind == "sdd-review":
            review_counts(m)
        marker_round(m)
    step = {"round": 1, "next": "review", "agent": "fresh"}
    last = markers[-1] if markers else None
    if last is not None:
        rnd = marker_round(last)
        review = last if last.kind == "sdd-review" else decided_review(markers, last)
        critical, high, medium, low = review_counts(review)
        above = critical + high + medium
        if last.kind == "sdd-decisions":
            # A fix whose finding came in the prompt (a failed check, a held question's answer) changed what no review has seen.
            unreviewed = not above and last.fields.get("source") != "prompt" and (not low or small_final_fix(code_repo, review, last))
            if unreviewed:
                step = {"round": rnd, "next": "approve"}
                if low:
                    step["unreviewed"] = fixes_range(markers)
            elif low and not above and rnd > ROUND_CAP and last.fields.get("source") != "prompt":
                # Lows alone always get their final fix, but past the cap one that can't land unreviewed would start another round.
                step = {"round": rnd, "next": "stop"}
            else:
                step = {"round": rnd + 1, "next": "review", "agent": "fresh"}
        elif above:
            # The cap hands a PR that doesn't converge to the user; the user's own review is them taking it back.
            fixing = rnd <= ROUND_CAP or last.fields.get("source") == "user"
            step = {"round": rnd, "next": "fix", "agent": "fresh"} if fixing else {"round": rnd, "next": "stop"}
        elif low:
            step = {"round": rnd, "next": "final-fix", "agent": "resume"}
        else:
            step = {"round": rnd, "next": "approve"}
    since = None
    if step["next"] == "approve" and pushes and markers:
        approved = marker_field(markers[-1], "commit")
        head = pushed_since(code_repo, pushes, slug, approved)
        if head:
            # A final fix that was to land unreviewed goes into the range: this review is there to cover it.
            since = f"{step.get('unreviewed', approved).split('..')[0]}..{head}"
            step = {"round": step["round"] + 1, "next": "review", "agent": "fresh"}
    if step["next"] in ("review", "fix"):
        step["model"] = "stronger" if step["round"] >= STRONGER_FROM else "default"
    if step["next"] == "fix" and t.meta.get("worker") == "light" and not t.meta.get("escalated"):
        step["escalate"] = step["round"]
    if markers:
        step["reviews"] = " ".join(str(m.id) for m in markers if m.kind == "sdd-review")
        step["decisions"] = " ".join(str(m.id) for m in markers if m.kind == "sdd-decisions")
        step["range"] = (since or fixes_range(markers)) if step["next"] == "review" else None
    reviews = [m for m in markers if m.kind == "sdd-review"]
    if step["next"] == "approve" and markers:
        step["commit"] = marker_field(markers[-1], "commit")  # what was reviewed or decided: a later push is neither
    if step["next"] == "approve" and reviews[-1].fields.get("risk") in RISKS:
        step["risk"] = reviews[-1].fields["risk"]
    if step["next"] == "approve" and "areas" in reviews[-1].fields:
        # A re-review reports the areas of its fix range only, so the PR's are those of all its reviews.
        areas = set()
        for m in (m for m in reviews if "areas" in m.fields):
            raw = m.fields["areas"]
            names = raw.split(",") if raw else []
            # A space cuts the list at it and leaves a token without a key: a shorter list would read as a diff outside those areas.
            stray = [t for t in MARKER_LINE_RE.match(m.body.split("\n", 1)[0].strip()).group(2).split() if "=" not in t]
            if stray or "" in names:
                raise Error(f"comment {m.id}: the sdd-review marker's areas={' '.join([raw, *stray])} must be <area>,<area> without spaces or empty names")
            areas.update(names)
        step["areas"] = sorted(areas)
    installed = os.path.normpath(os.path.join(HERE, "..", "..", "docs", "sdd", "dispatch.md"))
    step["rules"] = installed if os.path.isfile(installed) else "dispatch.md"
    return {"pr": number, **{k: v for k, v in step.items() if v not in (None, "")}}
