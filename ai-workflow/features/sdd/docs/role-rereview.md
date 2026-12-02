# Task Workflow: Re-review

A round after fixes verifies the fixes and reviews what they changed, not the PR again. In an orchestrated run, `role-review.md`'s "Rules", "Post" and "Handback" hold; this file replaces its "Read".

## Read

- `sdd brief <slug> --review`: the brief, every earlier review and decisions comment, oldest first, and the commit range of the fixes. They hold everything the round needs, so the PR's other comments don't need reading. Outside an orchestrated run, the earlier findings and what the worker did with each come with the request instead.
- Of `reviewing.md`, "Report", and of "Checks" only the sections the changed hunks fall under (its headings name them). `../testing.md`, "Prove a test can fail", when a test or a guard the round changed needs a probe. Not `overview.md` or the whole of `reviewing.md`.

## Re-review

Verify that each finding the worker fixed is fixed, review the changed hunks with the checks, and re-run `sdd validate`; don't re-review code the round didn't touch. Proofs carry over the same way: a test the worker or an earlier review proved keeps its proof while the round leaves it and the code it guards alone, so never probe those, and probe a test or a guard the round changed only where reading it leaves doubt (`reviewing.md`, "Tests test the feature"). Judge each finding the worker rejected by its reason: drop it when the reason holds, and re-raise it marked `re-raised`, with what the reason misses, when it doesn't, so the next fix worker knows a second rejection is `disputed`. One the orchestrator decided isn't raised again. The findings of the user's review (its marker has `source=user`) aren't yours to drop: re-raise one the fixes don't do as the user asked. When the range holds a merge from main, review the fix commits, not what main brought in. New findings are for regressions and for what the fixes introduced: say for each whether the fixes introduced it or it was there before, so the orchestrator can tell a loop that converges from one that doesn't. The report still ends with the risk level, rated on the PR as it now stands. The areas it names, and its marker's `areas=`, are those the fix range touches (`sdd areas` lists the ones in use), not the PR's: `sdd round` adds the earlier reviews' to them.
