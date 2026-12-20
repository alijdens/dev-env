# Task Workflow: The Hosting Service

How a PR is checked and lands on main is the repo's, not the workflow's: what has to pass first, the merge method, a merge queue. The workflow reaches the hosting service only through `sdd host <verb>`, with an integration it ships for each host the repo can select. GitHub, through `gh`, is the only one so far.

## What a repo records

In its agent-file section, next to the `sdd:` line; `sdd init --host github --merge-method <method> --auto-merge yes|no` writes them, and the setup skill asks for them.

- `sdd-host: github`: the hosting service. Without the line, GitHub.
- `sdd-merge: squash|merge|rebase [auto]`: how PRs merge (default squash), and with `auto`, that the host merges once the checks the branch requires pass, through the merge queue when the branch has one. On GitHub the repo must allow auto-merge. Without it, the merge happens at once or is refused.

## The verbs

`sdd host <verb> <args>` runs the verb in a checkout of the repo the PR belongs to, prints its result on stdout, and exits non-zero with the reason on stderr when it fails: 75 when the host stayed out of reach through a few minutes of retries, 1 when it refused. A new host is a class implementing the `Host` protocol, like `GitHubHost`, added to `HOSTS` beside it.

| Verb | Arguments | Does, and prints |
|---|---|---|
| `pr-create` | `<base> <head> <title> <body-file>` | Opens a PR; prints its URL, whose last number is the PR's number. |
| `pr-find` | `<branch> [unmerged]` | The numbers of the open PRs whose head is `<branch>`, one per line; with `unmerged`, those closed without merging too. |
| `pr-body` | `<pr>` | The PR's description. |
| `pr-state` | `<pr>` | One line, starting with one of the states below. |
| `pr-merge` | `<pr> [<head>]` | Asks the host to land the PR, the way the repo lands PRs: at once, once its checks pass, or through a queue. With `<head>`, only if that is still the PR's head. Fails when the host refuses. |
| `pr-cancel-merge` | `<pr>` | Withdraws a merge `pr-merge` asked for that hasn't happened yet. May fail when there is none. |
| `pr-ready` | `<pr>` | Marks a draft ready for review. |
| `pr-approve` | `<pr>` | Approves the PR. May fail: hosts refuse self-approval. |
| `comment-post` | `<pr> <file>` | Posts the file as a comment on the PR; prints the comment's ID. |
| `comment-list` | `<pr>` | The PR's comments, oldest first, as a JSON array of `{"id": ..., "body": "..."}`. |
| `comment-get` | `<pr> <id>` | One comment's body. |

The review loop keeps its markers in PR comments, so a host has to have them.

### PR states

| State | Means | The driver |
|---|---|---|
| `open` | No merge is pending. | Waits, after a merge it asked for (a queue may not show yet). |
| `waiting` | A merge is asked for and waits on checks or a queue. | Waits. |
| `merged` | It landed. | Finishes the task. |
| `closed` | Closed without merging. | Leaves it to the user. |
| `conflict` | It conflicts with the base. | Withdraws the merge; a fix worker merges main in. |
| `behind` | The base moved and the repo lands only branches up to date with it. | Withdraws the merge; a fix worker merges main in. |
| `failed <checks>` | A check the repo requires failed. | Withdraws the merge; a fix worker gets the checks' names. |

A fix after any of these goes to a review before the next merge request: a merge left pending would land the fix unreviewed, which is why it is withdrawn first.

The workflow's own PRs (claims, `sdd ship --merge`, `sdd done --merge`) wait until `pr-state` says `merged`, for up to 30 minutes, and fail on any state other than `open` or `waiting`.
