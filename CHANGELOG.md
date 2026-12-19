# Changelog

## 1.0.2 — 2026-12-19

- Windows: Ctrl+Break now stops a recording the same way Ctrl+C does, so the tape is still settled.
- A tape whose recording was stopped before settling now says so and names the command to finish it.
- CI: updated actions/checkout and actions/setup-python to their Node 24 versions.

## 1.0.1 — 2026-12-19

- Windows: recording now runs the app in its own process, so its database is closed before replays reset it.
- README images and links now work on PyPI as well as GitHub.

## 1.0.0 — 2026-12-19

First release.

- `record`: serve a WSGI or ASGI app and save every request, response and database change to a tape;
  `--run` drives the app with a script or test suite instead of by hand.
- `check`: replay tapes in a fresh process and report changed status codes, headers, JSON fields,
  text lines, database writes and crashes. Output as text, JSON, markdown or agent-oriented text.
- `approve`: accept current behaviour as the new baseline.
- Noise learning ("settling"): two replays right after recording find tokens, random ids and other
  values that vary on their own; disagreements with the recording are reported as setup problems.
- Timestamps compared by distance from the request time, so "now" matches "now" on any day.
- Tokens, cookies, CSRF fields and ids issued by the app are carried into later requests.
- SQLite seeds: the database is saved when recording and restored around every replay, with recovery
  if a run is interrupted. Other databases through a `reset` hook.
- `migrate` runs a schema migration against every tape's saved SQLite data.
- `coverage` for Flask, FastAPI/Starlette and Django routes.
- Claude Code Stop hook (`hook install`), GitHub Action, `GITHUB_STEP_SUMMARY` output, Python API.
