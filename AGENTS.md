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

## Tests

Run offline tests with `LLM_ROUTE=http://127.0.0.1:9/v1 uv run pytest -m "not model"`; run model tests (local model server up, `scripts/catix.sh up`) with `uv run pytest -m "model and not redteam" -k "not inject"`. A test that uses the `agent`, `bare_agent`, `judge` or `model` fixture is a model test (conftest marks it). Prompt-injection (`inject` in the name) and DeepTeam (`-m redteam`) runs are separate and slow.

Write a test when:
- a change alters behavior a user, the HTTP API or an MCP client can observe: one test per behavior, through the public entry point (route, tool, graph);
- you fix a bug: a regression test that fails without the fix; cite the trace id or commit in its docstring;
- you add or change a security or consent boundary (credentials, approval, path/ID validation, privacy of chats): one case per boundary per layer (direct tool, MCP server, HTTP, agent graph), not every malicious input at every layer.

Do not write a test that:
- pins a detail that changes with ordinary work: counts of tools or cases, exact prompt, docstring or `usage` wording, regexes over prompt text, exact kwargs passed to a library, settings defaults or ids copied from `settings`, exact float scores, key sets of internal dicts that are not a wire contract;
- checks wiring: that a monkeypatched value comes back, that something is registered, importable or `hasattr`, or only that a call does not raise;
- repeats a path another test already covers. Parametrize one case per distinct branch or input class; never cross independent axes (sync × async × every case): test sync and async once each where both exist;
- asserts exact model wording. Assert structure: the tool called, the label, the approval interrupt, the fact (a date, a number, a room).

Model tests are expensive (0.6 s a classifier case, 5–30 s an agent run); the whole model run must stay within about 3 minutes. Add a model test only for what a fake model cannot show: that a question is routed to the right tool, that the guardrail labels a new kind of input, that the agent refuses or answers at a boundary, that an answer carries the facts of its tool results, that a write stops at approval. One question per behavior, asked once; at most 3 guardrail cases per category. Everything else (validators, parsers, middleware, citations, state) is tested offline with `ScriptedModel` (`tests/test_roles.py`). Case lists for measuring quality belong in an eval dataset, not in pytest. A new model test replaces a weaker one when it would push the run past the budget.

When a change breaks a test that pins a mutable detail, delete or loosen that assertion instead of updating the pinned value. A test that needs a disposable database skips without its DSN; do not point it at a production database.
