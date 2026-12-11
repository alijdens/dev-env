# Committing and Writing a Pull Request

Load this file only when asked to commit or open a PR. These are general preferences; a repository's own docs (e.g. a repo-level `docs/pull-requests.md`) take precedence when they conflict.

## Commit mechanics

- Branch off the current branch unless told so; never commit directly to the main branch.
- Write commit messages as a short imperative subject line, plus a body only when the diff alone doesn't explain the *why*.
- Run the repository's checks (format/lint/type/tests, pre-commit hooks) before committing or opening the PR. Which of them run again after a rebase or a merge from the base branch is the repository's to say, in its own instructions; when it says nothing, run them all again. Name the commit the checks ran on when reporting them (the PR description or the report), so a reviewer can tell whether the checked tree is the one under review.
- Before committing, make sure there are no unrelated files in the index to avoid accidentally including unrelated changes.

## PR size

Aim for PRs of at most ~200 LOC, excluding comments and documentation. This is a target, not a hard limit: some changes can't be split sensibly, but a 1k LOC PR is hard to review well, so try to keep them small whenever possible.

Ways to get there:

- **Stack PRs.** Split a large change into a chain of smaller PRs, each a self-contained unit of work that can be reviewed and shipped on its own, even if nothing uses it yet (e.g. a lib function, then the service using it, then the endpoint exposing it).
- **Separate refactors from behavior changes.** Mechanical moves/renames go in their own PR before the change that needs them.
- **Test smart, not redundantly.** Large PRs are often large because of tests repeating the same checks at every layer.

## PR description

A PR description should let a reviewer understand *what* changed, *how to use it*, and *why it is built this way* — in that order, from the outside in. Favor incremental, concrete detail over prose.

### Scale the description to the change

The sections below are the *maximum* structure, not a checklist. Include a section only when it tells the reviewer something the title and diff don't; an empty-calorie section is worse than none.

- **Trivial changes** (one-liners, flag removals, version/config bumps, copy tweaks): a few sentences or bullets on what and why. No headings needed.
- **Small or UI-only changes**: an overview, plus a screenshot/recording for UI (if tools available). No code example, diagram, or layered pieces.
- **Larger changes touching several components or a public surface**: the full structure for its type.

Content rules that apply at every size:

- **Describe the final state, not the PR's history.** No earlier iterations, what a bot flagged along the way, what the agent couldn't access (except in a screenshot placeholder, below), or who provided what.
- **Don't restate the diff.** A file-by-file list of edits adds nothing; describe components and responsibilities only when the change spans enough of them that the diff alone doesn't show how they fit.
- **Key decisions are for choices a reviewer might question.** Skip trivia (e.g. "the import stays because it's still used") and justifications for not doing things nobody would expect.

### Showing user-facing changes

When the change is something a user sees (a page, a component, a CLI's output, a rendered document) and a picture says more than a paragraph, show it: run the change and capture a screenshot, or a short recording for an interaction or an animation, and put it in the description, showing the new state; add a "before" only when the change can't be judged from the new image alone (a layout, spacing or colour fix, a restyle), since the reader can already see the existing state on the base branch. When the repo's docs name a command for capturing screens, use it instead of writing a capture script or driving a browser by hand; otherwise use whatever browser tooling the session has (a browser automation tool or extension that can open the running app and take screenshots or GIF recordings). Start the app the way the repo's docs say and capture the real feature, not a mock. Crop to the relevant part, at most a viewport-sized capture and never a full-page one, and make sure no personal or private data is in the frame.

Skip it when the change isn't visible or an image adds nothing (a copy tweak the title already states, a change with no observable difference). If no browser tooling is available or the app can't be run in the session, leave a clearly marked placeholder for the author instead of describing what the screenshot would show.

Attach a capture to the PR, don't only save it locally:

- **With a CLI that uploads attachments.** The GitHub CLI does with `--attach` (gh 2.99 or newer; not on GitHub Enterprise Server). Save the capture in the folder of the description's local copy (below), which is the branch's own, reference it from the body by name, `![The login error state](./login.png)`, and push with `pull-pr-description --push <PR id> --attach ./login.png`: the reference is rewritten to the uploaded asset, and the local copy takes GitHub's version, so the next push keeps it. A new PR is opened first and gets its captures with that push. A non-zero exit may still have updated the PR with the files that did upload: run `pull-pr-description <PR id>` and handle its status before retrying. If the flag is unknown or the host refuses the upload, treat the CLI as one that can't upload; don't upgrade or re-authenticate it.
- **Otherwise, with browser tooling.** Upload the file in the PR page's description editor, copy the URL it inserts into your local body and push that the usual way, without saving the description in the page, which would overwrite edits made since you last synced it. If the upload doesn't go through on the first try (e.g. the file picker can't be driven), stop.
- **When it can't be attached,** the placeholder names the local file and says why: the error the upload gave, or that the session had neither a CLI that uploads nor browser access. The report says the same.

### Formatting rules

- Use fenced code blocks for examples (with a language) and `mermaid` blocks for diagrams.
- Keep Mermaid node labels on a single line each (embedded newlines break rendering).
- Prefer short, punchy bullets over long paragraphs, especially for decisions.

### Structure by PR type

Pick the structure matching what the PR is; for mixed PRs, lead with the dominant type.

**Features** — sections in order:

1. **Feature overview** — a short summary of what the change adds: the problem first, then the one-line shape of the solution. No implementation detail here.
2. **Usage example** — how the feature is used, from the consumer's side:
   - For a code/API surface (lib function, endpoint, CLI, config): the smallest snippet a consumer would write, plus the observable runtime behavior (inputs, outputs, notable states).
   - For UI: a screenshot or short recording of the new state (plus a "before" only when the new image alone can't show what changed, e.g. a layout or colour fix). See "Showing user-facing changes" below.
   - Skip it for internal changes with no consumer-facing surface.
3. **Implementation details** — only when the change spans several components; a layered, outside-in explanation of how the data flows:
   - A `mermaid` **data-flow** chart only when the path crosses several boundaries non-obviously (entry point → transport/persistence → runtime → effect). Never for a linear chain of two or three nodes.
   - A **layered pieces** list: each component and its single responsibility.
   - A **Key decisions** subsection: short bullets, one per non-obvious choice, each stating the decision and the *why* in a sentence or two — trade-offs, alternatives rejected, layering/constraint reasons. This is where design intent lives; keep it tight.

**Bug fixes** — sections in order:

1. **The bug** — what is broken and its root cause.
2. **How it manifests** — the observable symptom: what a user/system sees, and how to reproduce it if non-obvious.
3. **The fix** — how the change resolves it, plus any Key decisions if the fix involved non-obvious choices.

For a small fix, these can collapse into a short paragraph each, or fewer if the title already says it.

**Config, docs, chores** — no usage example. A short overview of what changed and why is usually enough; add Key decisions only if a choice was non-obvious. When the change must be deployed/merged in a specific order relative to other PRs, say so explicitly.

Skip Tests/Docs sections and test-plan checklists unless a reviewer needs specific guidance about them — the diff already shows the tests.

### Writing and updating the description

Write the description in the local copy `pull-pr-description` keeps (on `PATH`), not in a file of your own: the copy is the branch's, so agents working in parallel never share one, and the script refuses to push over changes made on GitHub in the meantime. Pass `-R owner/repo` after the PR id or branch when outside the PR's repo.

- **A new PR:** `pull-pr-description <branch>` prints `path:` and `status: none` while the branch has no PR. Write the body at that path and open the PR with `gh pr create --body-file <path>`; later runs by PR id find the same file.
- **An existing PR:**
  1. Run `pull-pr-description <PR id>`. It syncs the description into the local copy and prints `path:` and `status:`.
  2. Read the file only when `status` is `new` or `updated`. On `unchanged` your earlier read is still current; on `conflict` GitHub changed while the local file has unpushed edits: read GitHub's version at the printed `remote:` path and merge its changes into the local file, keeping both sides' intent. Ask the user only if the two sides contradict each other.
  3. Edit the file.
  4. Push with `pull-pr-description --push <PR id>`. It syncs first and refuses on a conflict, which it keeps reporting until the file is edited (handle it as in step 2), and afterwards the local copy matches GitHub's.

When not specified, default to opening PRs in "draft" rather than ready to review.
