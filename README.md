# unbroken

**Record how your Python web API behaves. After every change (yours or your coding agent's), replay it and see exactly what's different.**

[![CI](https://github.com/knightrider-GH/unbroken/actions/workflows/ci.yml/badge.svg)](https://github.com/knightrider-GH/unbroken/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/unbroken)](https://pypi.org/project/unbroken/)
[![Python](https://img.shields.io/pypi/pyversions/unbroken)](https://pypi.org/project/unbroken/)

![unbroken check showing a boolean that became an integer, a changed status code and a delete that turned into an update](https://raw.githubusercontent.com/knightrider-GH/unbroken/main/docs/assets/check.svg)

Coding agents are good at refactoring a backend and bad at noticing what they broke along the way. A field
that used to be `false` is now `0`. A `422` became a `400`. `DELETE` now quietly updates a row instead of
removing it. Your tests don't cover it, because most endpoints don't have tests.

unbroken gives you that coverage without writing any. You use the app once while it records; from then
on, `unbroken check` replays those exact requests against your current code and your development database,
and reports every response and every database write that came out differently.

Works with Flask, FastAPI, Django, Starlette and any other WSGI or ASGI app. Python 3.10+,
on Linux, macOS and Windows.

[Try the Django orders demo](examples/django_orders/) to catch a missing database write even when the API
returns `200 OK` and the same JSON. Run it with SQLite or [local PostgreSQL](examples/django_orders/README.md#optional-postgresql-run).

## Install

```bash
pip install unbroken                # Flask, Django, any WSGI app
pip install "unbroken[asgi]"        # FastAPI, Starlette and other ASGI apps (adds uvicorn for recording)
```

## Sixty-second tour

```bash
unbroken init                 # finds your app and SQLite database, writes the settings
unbroken record smoke         # serves your app on :8000 — click around, call it from your frontend,
                              # curl it, then press Ctrl+C
```

```text
Recording smoke from flask.Flask (WSGI) on http://127.0.0.1:8000
    1 POST /login  200
    2 GET /notes  200
    3 POST /notes  201   db: notes +1
    4 PATCH /notes/1  200   db: notes ~1
    5 DELETE /notes/1  204   db: notes -1

Saved 5 requests. Replaying twice to learn what varies on its own…
✓ Tape smoke is ready (5 requests).
  These vary between runs and will be ignored: 1 value (body.token).
```

Now change some code, or ask your agent to, and run:

```bash
unbroken check
```

Everything that behaves the same stays quiet. Anything that doesn't is shown with the exact field, the old
value and the new one, including rows the request used to insert, update or delete. If a request now
crashes, you get the exception and the file and line it came from.

Was the change intended? Make it the new baseline:

```bash
unbroken approve
```

Tapes live in `.unbroken/tapes/` as readable JSON. Commit them: when behaviour changes on purpose, the
tape diff shows up in code review next to the code that caused it.

## What gets compared

| | |
|---|---|
| **Status codes** | `201 → 500` |
| **Headers** | content type, cookies, caching, CORS, anything the app sets |
| **JSON bodies** | field by field: `body.items[2].price  12.5 → "12.50"  (number became string)` |
| **HTML and text** | line by line, as a small diff |
| **Database writes** | rows inserted, updated and deleted by each request (SQLite out of the box; PostgreSQL, MySQL and others with a reset hook) |
| **Crashes** | `ZeroDivisionError: division by zero` at `orders/views.py:42` |

## Why it doesn't cry wolf

Replaying real traffic usually drowns you in noise: timestamps, tokens, random ids. unbroken deals with
that before you ever see it:

- **It learns what varies on its own.** Right after recording, it replays the tape twice against the same
  code. Anything that differs between those two runs (session tokens, UUIDs, CSRF fields, signed cookies)
  is noise and gets ignored from then on. If the replays disagree with the *recording* but not with each
  other, that's a setup problem, and you're told instead of it being silently hidden.
- **"Now" stays "now".** A `created_at` from Monday and one from Friday both mean "the current time", so
  they match. So do values like "expires in 30 days". A fixed date from your seed data still has to match exactly.
- **Server-issued values are carried forward.** If login returned a new token, the following requests
  send the new token. The same goes for cookies, CSRF tokens in HTML forms, and ids in URLs like `/orders/<id>`.
- **Every replay starts from the same data.** For SQLite, the database is saved when you record, swapped in
  for each replay and put back afterwards, so your development data is left alone. Other databases use a
  `reset` function you provide.
- **Reordered lists are reported as reordered**, matched up by `id`, not as twenty unrelated changes.

The details are in [docs/how-it-works.md](https://github.com/knightrider-GH/unbroken/blob/main/docs/how-it-works.md).

## Using it with coding agents

**Claude Code.** Add a Stop hook:

```bash
unbroken hook install          # personal (.claude/settings.local.json)
unbroken hook install --shared # for the whole team (.claude/settings.json)
```

When Claude finishes a turn, unbroken replays your tapes. If behaviour changed, the report goes back to
Claude, which then fixes the regression or explains why the change is intended. It only runs when files
actually changed, and it never blocks the same turn twice.

**Codex, Cursor, Aider and others.** Put this in `AGENTS.md` (or your rules file):

```markdown
After changing backend code, run `unbroken check --format agent`.
If it reports changes you didn't intend, fix them. Never edit files in `.unbroken/`.
```

More in [docs/agents.md](https://github.com/knightrider-GH/unbroken/blob/main/docs/agents.md).

## In CI

```yaml
- run: pip install -r requirements.txt
- uses: knightrider-GH/unbroken@v1
```

The job fails when behaviour changed, and a summary of the changes is added to the run page. Plain
`unbroken check` works in any CI too: exit code `0` means nothing changed, `1` means behaviour changed,
`2` means a tape couldn't be replayed.

## Recording without clicking around

`--run` starts the app, runs a command against it, and stops when the command finishes. The command gets
the app's address in `$UNBROKEN_URL`:

```bash
unbroken record checkout --run "python scripts/checkout_flow.py"
unbroken record e2e --run "npx playwright test"
unbroken record api --run "pytest tests/e2e -q"
```

This is also how an agent can record a tape for an endpoint it just wrote.

## Commands

| Command | What it does |
|---|---|
| `unbroken init` | Find the app and database, write the settings, ignore `.unbroken/tmp/` in git |
| `unbroken record NAME` | Serve the app and save every request to a tape (`--run CMD`, `--port`, `--force`) |
| `unbroken check [TAPE...]` | Replay and report differences (`--format text/json/markdown/agent`, `--verbose`) |
| `unbroken approve [TAPE...]` | Accept current behaviour as the new baseline (`--yes` to skip the prompt) |
| `unbroken list` / `show NAME [N]` | See what's recorded, or one exchange in full |
| `unbroken coverage` | Which routes your tapes exercise, and which they don't |
| `unbroken migrate "CMD"` | Run a schema migration on every tape's saved SQLite data |
| `unbroken settle NAME` | Re-learn a tape's noise after fixing a setup problem |
| `unbroken hook install` | Run checks when Claude Code finishes a turn |

From Python:

```python
import unbroken

report = unbroken.check()
assert report.ok, report.text()
```

## Settings

`unbroken init` writes these for you, into `pyproject.toml` under `[tool.unbroken]` (or `unbroken.toml`):

```toml
[tool.unbroken]
app = "myapp:create_app()"                  # or "main:app", "mysite.wsgi:application"
database = "sqlite:///instance/app.db"      # optional: watch what each request writes
reset = "tests.support:reset_db"            # optional: for PostgreSQL/MySQL, put the DB in a known state
env = { DATABASE_URL = "sqlite:///instance/app.db", SECRET_KEY = "dev" }
ignore = ["body.meta.request_id"]           # values that are allowed to change
secrets = ["API_KEY"]                       # masked as ${API_KEY} in tapes, filled in on replay
```

All the options, with examples for Flask-SQLAlchemy, Django and PostgreSQL, are in
[docs/configuration.md](https://github.com/knightrider-GH/unbroken/blob/main/docs/configuration.md).

## How it compares

- **[Keploy](https://github.com/keploy/keploy)** also records real traffic and replays it, and it's much
  broader (any language, mocks for every dependency). It captures traffic with eBPF, which needs Linux
  (elsewhere it runs through Docker or WSL), and during replay the database is a mock built from the
  recorded queries. unbroken goes the other way: it's a `pip install` that runs natively on any OS, it
  replays against your real code *and* your real database, and it compares what the database ended up
  containing. That difference matters when an agent rewrites your queries: the SQL changes, so recorded
  mocks stop matching, while the rows written should still be the same.
- **Snapshot testing** (syrupy, pytest-snapshot) is great when you already have tests to attach snapshots to.
  unbroken is for the endpoints that don't have tests yet.
- **VCR.py / pytest-recording** record the HTTP calls your app *makes*. unbroken records the calls your app
  *receives*. They work well together.
- The noise learning borrows the idea behind Twitter's [Diffy](https://github.com/opendiffy/diffy): compare
  two runs of the same code to find out what's random.

## Limitations

Worth knowing before you rely on it:

- **Outgoing calls are made for real.** If your app calls a payment API or sends email during a request,
  replays do too. Point those at a sandbox with `env`, or the responses that depend on them will show up as noise
  or as changes.
- **Requests are recorded one at a time.** That keeps database changes attributable to the right request;
  it's not meant for recording production load.
- **Databases are read in full after each request.** That's fine for development data; tables over
  `max_rows` (default 20,000) are skipped with a warning.
- **WebSockets and streaming responses (Server-Sent Events) aren't recorded.** The rest of the session still is.
- **Work that finishes after the response** (threads, task queues) shows up under whichever request comes next.

## Contributing

Bug reports with a small app that reproduces them are the most useful thing you can send.
See [CONTRIBUTING.md](https://github.com/knightrider-GH/unbroken/blob/main/CONTRIBUTING.md) to get a development setup running.

## License

MIT
