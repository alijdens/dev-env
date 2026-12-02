# Principles

## Stack and boundaries

- Scripts are single files in Python 3 (standard library only) or bash: a machine needs only `python3`, `git` and `gh`. A new dependency needs an ADR.
- Shared instructions, docs and skills are tool-agnostic; anything specific to one tool lives under that feature's `plugins/<tool>/`.
- Everything is project-agnostic: no practices of a particular project, and no features built for one repo. Those belong in that project's own docs.

## Compatibility

- No path points into one machine's filesystem: an install on a fresh OS works without editing any path. Paths are relative to the checkout, to `$HOME`, or go through `{{AI_WORKFLOW_DOCS_DIR}}`.
- Tools load only the rendered copies in `.rendered/`, so editing the working tree never changes what a running agent or process uses; `install.sh` never edits tracked files.

## Security and privacy

- Everything under `ai-workflow/` stays generic and publishable: no personal information, employer or internal names, credentials.

## Quality

None.

## Definition of done

None.
