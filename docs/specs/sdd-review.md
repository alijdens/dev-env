---
title: Reviews in the task workflow
areas: [sdd/review]
arch: [2026-11-18-review-state-lives-in-pr-comments]
rules: [2026-10-31-the-user-owns-the-decisions]
---

# Reviews in the task workflow

## Summary

Every task PR goes through review rounds: a fresh reviewer rates the PR's findings and risk, a fresh fix worker applies or rejects them, and a re-review looks only at the fixes, until no finding above low is left. A PR that needs a decision is held on a question. The review checks what the PR claims against what it does, whether its dependents can build on it, and the project's checks; the implementer proves its tests, and the review probes only where reading can't settle it. The how-to is `reviewing.md` and the role files; this spec keeps why.

## Rounds converge, and lows end them

A round is a review and the fixes it asks for. Fix rounds go to a new worker, started once the previous one has reported. A re-review gets the commit range of the fixes and the decided findings, and reviews only those. A round with only low findings goes as one last fix of all of them to the worker that made the last commit, by message; that fix isn't reviewed again when it is small (every low fixed, no file added, at most 20 changed lines, generated files and a clean merge of main left out), and goes to a re-review otherwise, so no PR merges with a low left aside. Past five rounds with findings above low still open the PR goes to the user, and so does a final fix past them that can't land unreviewed; lows alone always get their final fix. Risk has two parts, what the change touches and what is left open, so the same kind of change gets the same level from any reviewer.

Why: in one run (2026-10-30) each round was a fresh reviewer that re-read the whole diff, re-ran the full check suite and found a new handful of lows every time, so the loop kept going on nits. Rounds weren't defined (2026-10-31), so model escalation and re-reviews were applied ad hoc, and floors made most PRs `high`, rated differently by different reviewers. Resuming the worker that built the PR for its fixes (2026-11-15) re-read its whole build context on every turn, a one-line doc fix included. Starting a new worker only for a round's last lows (2026-11-18) loaded the docs, the brief and the PR thirteen times to edit a few lines.

## A PR that needs a decision is held

A finding that changes an accepted decision, breaks a principle or shows a criterion the code can't meet is flagged `hold`: the question ships to main so `sdd blockers` shows it, the task stays in progress, and once the question is answered a fix worker gets the answer. See `2026-10-31-the-user-owns-the-decisions`.

## The review checks claims, not names

Acceptance criteria, the PR description's claims and guarantees stated in words in the Goal or an ADR are each checked against the diff and mapped to something observable. A criterion the code contradicts is not met, even when the deviation is recorded as a question; a deviation from an ADR needs the ADR changed. Notes added during implementation don't settle assumptions; a criterion moved to another task leaves a dated line.

Why, from five merged tasks re-reviewed from scratch (2026-10-29), each of which had passed one or two rounds: a criterion "recursion is bounded" was ticked from a test's name, and the test used a fan-out below the limit; a legacy bridge looked users up by email against two criteria, recorded honestly as a question the review accepted; resending a failed invitation answered 200 with the previous send's timestamp while the PR description said it would be null; a Goal said accepting an invitation "also verifies the address" and nothing marked anything verified. Three of five PRs added Notes to their own task that changed observable behavior without a question.

## The PR leaves room for its dependents

Both briefs carry each dependent task's Goal and criteria, without its Notes. The worker leaves room for them without building them; the reviewer checks the shapes they need are there, and that a changed port updates the implementing task's criteria.

Why: four of five re-reviewed tasks (2026-10-29) shipped shapes their dependents would rework: a delete with no transaction-taking variant where a dependent must compose it, an authenticator returning a bare principal where scopes will be needed, an upsert kept unexported with its projection already copied into a second package. When only the review brief carried the dependents (2026-11-18), three PRs were flagged on what their dependents needed, and review briefs grew too long to print.

## The proof is the implementer's

The implementer proves each guard's test by mutating the guarded line. A review reads the test and probes only in a closed list of cases where reading can't settle it (wiring the test doesn't show, a query filter, a bound with cached state, a branch only a race reaches, a weak-looking test before it is reported). A re-review keeps earlier proofs while the round leaves the test and its code alone. In an orchestrated run, the review probes in the task's worktree when it is clean at the PR's head, and the driver restores the worktree after the review.

Why (2026-12-01): each round-1 reviewer set up a worktree of its own and ran the worker's probes again, adding minutes and turns to every round on a contended machine. The list is closed on purpose: told to probe "on doubt", an agent probes always or never. The cost accepted: nothing verifies that the worker probed, so a weak test that reads fine and falls outside the list passes review; when one slips through, its case joins the list. A reviewer stopped mid-probe can't restore its mutant, and the next fix worker would commit it, hence the driver.

## Cases behind specific checks

Each of these led to a check in `reviewing.md`; without the case, the next edit would remove the check as noise. When a check there is added or changed because something slipped through a review, its case goes here, or in the section above it explains. All from the 2026-10-29 re-review unless dated.

- **Bounds at and past the boundary, and what the error path leaves cached.** A depth-limited check memoized per node but deleted the entry when a node hit the limit, and the union kept trying siblings: exponential time once any branch hit it.
- **Settings that gate trust, and what a flag flip does to stored rows.** Login identities stored the provider's verified-email flag and decided at link time whether to trust it; rows written while trust was off became link targets once an operator turned it on, an account-takeover path through a config change. The review rated auth `high` with no auth check to earn it.
- **Statement order against a concurrent insert.** A delete swept derived tuples before deleting the owning row, orphaning a concurrent tuple on an MVCC engine, against a stack decision not to rely on a single writer.
- **Each declared permission denied to a principal holding the neighbouring ones.** Route tests used an owner (every permission) and a stranger (none), so a wrong permission on a route would have passed.
- **Data-exposure principles on list and read endpoints too.** A share token was in every row of a listing the assistant loads, against a principle about sending the model only what it needs; the reviewer applied it to the create path only.
- **Test gaps seen more than once:** assertions that only check "some error"; concurrency tests whose goroutines may all take the fast path; invariant tests asserting rows but not derived data; a table-rebuild migration whose test didn't check the index came back; wiring a wrong constant would silently defeat; assumptions in questions with no test pinning them.
- **Mutate with the test cases named, and a time limit on bounds** (2026-12-01): "mutate the line, run the test" named no filter, so a guard in a large integration file ran the whole file once per mutant.
