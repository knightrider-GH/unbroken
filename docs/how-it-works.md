# How unbroken works

This page is for when you want to know why unbroken reported something, or didn't.

## Recording

`unbroken record NAME` imports your app (the `app` setting) and serves it behind a small middleware:
werkzeug's development server for WSGI apps, uvicorn for ASGI apps. Each request is handled one at a time.
For every request it saves:

- the request: method, path, query string, headers (minus connection and browser noise like
  `sec-fetch-*`) and body;
- the response: status, headers (minus `date`, `server` and `content-length`) and body;
- if a `database` is set, the rows the request inserted, updated and deleted;
- the time the request started.

Compressed responses are decompressed before they're stored, and `Accept-Encoding` is removed from requests
so the app doesn't compress in the first place. Server-Sent Events and WebSockets pass straight through
without being recorded.

The tape is written after every request, so stopping the recorder hard (closing the terminal) doesn't lose
what was recorded.

### Starting data

A replay is only meaningful if it starts from the same data the recording did.

- **SQLite, no reset hook.** When recording starts, *before* the app is imported, the database file is
  dumped as SQL to `.unbroken/seeds/NAME.sql` (including `sqlite_sequence`, so autoincrement ids repeat,
  and `PRAGMA user_version`). If the file doesn't exist yet, that's recorded too, and replays start
  without it, exactly as the recording did.
- **A `reset` hook.** Your function runs before recording and before each replay. For WSGI apps it runs
  right after import; for ASGI apps it runs at startup, just before the app's own lifespan startup. It may
  take the app as its only argument and may be `async`.
- **Neither.** Replays use whatever is in the database at the time. Fine for apps without a database.

## Replaying

Every replay runs in a **fresh Python process** (`python -m unbroken.worker`). Module-level state such
as caches, in-memory sessions and counters starts out the same way it did when the recording began, and if
the app crashes the interpreter, unbroken itself is unaffected.

There's no server and no network during replay. WSGI apps are called directly; ASGI apps are driven through
their `lifespan` and `http` scopes in one event loop, the way uvicorn would. The `Host` header from the
recording is kept, so absolute URLs the app generates come out the same.

For SQLite seeds, the parent process:

1. copies your current database to `.unbroken/tmp/db-backup.sqlite` (using SQLite's backup API, so a
   database in WAL mode is copied correctly);
2. writes a marker file;
3. loads the seed into the database path, starts the worker, waits;
4. restores your copy and removes the marker, even if the worker crashed or timed out.

If unbroken itself is killed between steps 2 and 4, the marker tells the next unbroken command to put your
database back first. Only one unbroken process replays in a project at a time (`.unbroken/tmp/replay.lock`).

If you'd rather nothing ever touches your development database, point the app at a separate file while
unbroken runs, via `env`:

```toml
[tool.unbroken]
database = "sqlite:///.unbroken/tmp/replay.db"
env = { DATABASE_URL = "sqlite:///.unbroken/tmp/replay.db" }
```

### Carrying values forward

When the app hands out a value during a replay that differs from the recording, unbroken substitutes the
new value wherever the old one appears in later requests:

- string values in JSON responses that look like tokens (letters and digits, no spaces);
- tokens embedded in HTML or text, such as hidden CSRF fields or links with `?token=...`;
- cookies set with `Set-Cookie`, matched by name;
- `Location` and `ETag` headers, and headers whose names mention token, session, csrf or id;
- integer ids, but only from fields named `id`, `pk`, `uuid` or `*_id`, and never from inside lists
  (if a list is merely reordered, pairing items by position would map one record's id onto another's).

Substitutions apply to the path, query string, headers, cookies and body of later requests.

## Comparing

Each exchange becomes a tree:

```json
{"status": 201, "headers": {...}, "body": {...}, "db": {"orders": {"added": [...]}}}
```

and two trees are walked side by side. Paths are written like `body.items[2].price`,
`headers.content-type` or `db.orders.added[0].total`.

- **Types matter.** `1` vs `1.0`, `true` vs `1` and `"5"` vs `5` are all changes, because clients can tell
  them apart.
- **Lists of records** that share an `id` (or `uuid`, `pk`, `key`, `slug`, `code`) are matched by that id.
  A reorder is reported once, and each record is compared with its twin.
- **Text and HTML** are compared line by line. Changed lines are shown as a diff.
- **Binary bodies** are compared by SHA-256. Responses over `max_body` bytes are stored only as a hash.

### Time

Two values that differ are checked for timestamps (ISO 8601 and HTTP dates, whole or inside text, plus
Unix epoch numbers in seconds or milliseconds). If the text around them is identical and each timestamp
sits the same distance from the moment its request was made (within two minutes, or the same number of
days for plain dates), they're treated as equal. Naive timestamps are read both as UTC and as local time,
so `datetime.utcnow()` and `datetime.now()` both work, on your machine and on a CI runner in another time zone.

What this doesn't cover: values derived from the date in other ways, such as "member for 45 days". Add those
to `ignore`.

## Learning noise ("settling")

Right after recording, the tape is replayed twice, at least a second apart so second-resolution timestamps
and signed cookies differ.

- Paths that differ **between the two replays** are noise. Indices are generalised (`body.items[*].token`)
  and stored in the tape's `volatile` list. For text bodies, the varying part of each line becomes a
  pattern (`line:<regex>`) instead, so the rest of the page is still checked.
- Paths that differ between the **recording and the replays**, but not between the replays, mean the
  replay doesn't start where the recording did. That's reported as a problem. Typical causes are a random
  `SECRET_KEY` generated at startup, a missing `reset` hook, data changed by another process, or calls to
  outside services. If those differences are expected, `unbroken settle NAME --lenient` accepts them as noise.
- A status code that differs between replays means the endpoint is flaky. That tape can't be used as a
  baseline until it's fixed.

A noise path still has to *exist*: if `body.token` is ignored as noise but disappears from the response, that's
reported.

`approve` replays once more after you confirm, so noise that only shows up with the new behaviour is
learned too.

## The tape format

```json
{
  "unbroken": 1,
  "name": "checkout",
  "app": "shop:app",
  "recorded_at": "2026-12-19T13:05:02.114+05:30",
  "state": {"kind": "sqlite", "seed": "seeds/checkout.sql", "existed": true},
  "settled": true,
  "volatile": ["body.id", "db.orders.added[*].id"],
  "exchanges": [
    {
      "at": "2026-12-19T13:05:03.020+05:30",
      "request": {"method": "POST", "path": "/orders", "headers": {...}, "encoding": "json",
                  "json_format": "spaced", "body": {"product_id": 1, "quantity": 2}},
      "response": {"status": 201, "headers": {...}, "encoding": "json", "body": {...}},
      "db": {"orders": {"added": [...]}, "products": {"changed": [...]}}
    }
  ]
}
```

Request bodies are stored as parsed JSON only when re-serialising gives back the exact bytes that were
sent (`json_format` records how they were formatted); otherwise they're stored as text or base64. Responses
are compared by meaning, so their formatting doesn't matter.

You can edit `volatile` by hand. Anything you add to `ignore` in the settings applies to every tape.
