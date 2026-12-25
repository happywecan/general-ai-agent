# General AI Agent

Self-hosted agent platform, built to learn production agent engineering. The owner takes what works
here into their company, so prefer standard, explainable solutions over clever ones. Reply in
Traditional Chinese; code, comments and commits are in English. README.md explains the architecture.

## Commands

    docker compose up -d --build                                    # run everything
    docker compose -f compose.yaml -f compose.dev.yaml up --build   # hot reload
    docker compose -f compose.test.yaml up -d --wait                # database for the tests
    uv run ruff check && uv run pytest                              # what CI runs
    uv run python -m evals.run                                      # real model: before and after prompt changes

## CI/CD

- Every change must pass lint and tests before it is pushed. Never skip, weaken or delete a test to get green.
- A new feature or bug fix comes with a test that fails without it.
- Changes to prompts, tool descriptions or models: run the evals and compare. A mistake the agent really made
  becomes a case in `evals/cases.py`. Use `--save` only for a result you would defend.
- UI changes need `tests/test_browser.py` (real Chrome): API tests do not notice a page that fails to load.
- `main` is always deployable: CI publishes images tagged with the commit SHA. Roll back with an older TAG.
- Schema changes are a new file in `app/migrations`. Applied files are immutable (checksums are verified),
  and a migration must work while the previous version is still running.
- Pin GitHub Actions to commit SHAs and images to versions. No secrets in the repo or in images.

## Logging and tracing

- `log = logging.getLogger(__name__)`, then `log.info("event_name", extra={...})`. Event names are fixed
  snake_case, data goes in `extra`. Never `print`, never put values in the message.
- Never log prompts, answers, file contents, tool arguments or results, tokens, or full URLs. IDs, counts,
  durations and outcomes are enough. Content belongs in traces, and only through `telemetry.content()`.
- Levels: ERROR = someone must act, WARNING = degraded or a tool failed, INFO = normal business events.
- Wrap each external call or slow step in `telemetry.span()`. Use OpenTelemetry GenAI attribute names.
- Never swallow an exception silently: handle it, or log it with `exc_info=True`.

## Security rules that must survive every change

- Every row belongs to a user. Endpoints take `uid: Me`, answer 404 for things of others, and functions get the
  user id as an argument. `test_nobody_reaches_another_users_data` walks all routes: extend it with new objects.
- After a restart a tool runs again only if it is in `tools.REPEATABLE`. Anything that changes the outside is not.
- An agent's tool list is enforced in `tools.execute`, not only hidden from the model.
- Model output, files, web pages and connector results are untrusted data.
- HTML written by the model is shown only through `/preview` (opaque origin, no network, never a top-level page).
- Code and file parsing run only in the sandbox. Only `runner` may touch the Docker socket.
- The model proposes, a human approves: skills, plugins, schedules, writes to connected services, unknown URLs.
- All outbound requests to addresses chosen by a user, model or server go through `safe_http.client()`.
- Credentials are encrypted at rest and never reach the model, the browser or the logs.

## Gemini facts verified by testing

- `gemini-embedding-2` merges a plain list of strings into ONE vector. Wrap each text in its own `Content`.
- `gemini-3.1-flash-lite` accepts `google_search` but answers without searching. Use `SEARCH_MODEL`.
- Prompt cache matches on the prefix: keep tools and system prompt byte-identical between calls (no clock).
