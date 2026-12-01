# AGENTS.md

## Committing

The repository uses [Conventional Commits](https://www.conventionalcommits.org/).

When finishing a task with code changes:

- Stage only the relevant changes, not the whole working tree or unrelated diffs. Never stage secrets (`.env`, credentials).
- Draft a concise conventional commit message matching the recent `git log` style. Focus on why the change was made.
- Always include a scope, e.g. `feat(ask): ...`. For a few areas use comma-separated scopes: `chore(ask, calendar): ...`. For repo-wide changes use `general`: `docs(general): ...`.
- Base the message on the full staged diff (`git diff --cached`, all files being committed), not only the last edit in the chat. One commit = one message covering the whole staged set.
- If the change is tied to a GitHub issue, add a trailer in the commit body: `Closes one-zero-eight/monorepo#123` when the commit closes the issue, or `Relates one-zero-eight/monorepo#123` when it only relates to it.
- Do not run `git commit` unless the user explicitly asks.
