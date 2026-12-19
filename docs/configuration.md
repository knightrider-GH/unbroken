# Configuration

Settings go in `pyproject.toml` under `[tool.unbroken]`, or in a standalone `unbroken.toml` with the same
keys and no table header. unbroken looks in the current folder and its parents; the folder holding the
settings is the project root, and relative paths are resolved from there.

Unknown keys are rejected, so typos don't go unnoticed.

| Key | Default | Meaning |
|---|---|---|
| `app` | *required* | Import path of the app: `"app:app"`, `"main:api"`, `"myapp:create_app()"` (factory), `"mysite.wsgi:application"` |
| `interface` | auto | `"wsgi"` or `"asgi"`, if detection gets it wrong |
| `database` | none | Database to watch. `sqlite:///relative/path.db`, `sqlite:////absolute/path.db`, or any SQLAlchemy URL |
| `reset` | none | `"module:function"` that puts the database in a known state before recording and each replay |
| `env` | `{}` | Environment variables for recording and replays. `$VAR` and `${VAR}` are expanded |
| `pythonpath` | `[]` | Extra import paths, e.g. `["src"]` |
| `ignore` | `[]` | Paths whose values may change, for every tape |
| `ignore_tables` | `[]` | Tables to leave out of database tracking |
| `secrets` | `[]` | Names of environment variables whose values are masked in tapes |
| `exclude` | static files | URL patterns not to record. Default: `/favicon.ico`, `/static/*`, debug toolbars |
| `timeout` | `120` | Seconds a single replay may take |
| `max_body` | `262144` | Responses larger than this many bytes are stored only as a hash |
| `max_rows` | `20000` | Tables with more rows than this aren't tracked |
| `dir` | `".unbroken"` | Where tapes, seeds and temporary files go |

## `app`

Anything `uvicorn` or `gunicorn` would accept, plus factories:

```toml
app = "app:app"                    # Flask, FastAPI, Starlette...
app = "myapp:create_app()"         # Flask application factory
app = "mysite.wsgi:application"    # Django (set DJANGO_SETTINGS_MODULE in wsgi.py or in env)
app = "mysite.asgi:application"    # Django under ASGI
```

If your code lives in `src/`, add `pythonpath = ["src"]` (`unbroken init` does this for you).

## `database`

With a SQLite file, unbroken saves its contents when you record and restores them around every replay.
Nothing else is needed.

```toml
database = "sqlite:///instance/app.db"
```

Flask-SQLAlchemy puts relative SQLite paths in the `instance/` folder, so `SQLALCHEMY_DATABASE_URI =
"sqlite:///app.db"` usually means `database = "sqlite:///instance/app.db"` here. `unbroken init` finds
the real file for you.

For anything else, give the URL and add a `reset` hook. Reading these needs SQLAlchemy and a driver:
`pip install "unbroken[sql]" psycopg` (or `pymysql`, etc.).

```toml
database = "postgresql+psycopg://dev:dev@localhost/shop_dev"
reset = "shop.devtools:reset_db"
```

### After a schema change

Each tape starts from the SQLite data saved when it was recorded, so a new migration doesn't reach it on its
own. Run the migration against every tape's saved data:

```bash
unbroken migrate "alembic upgrade head"
unbroken migrate "flask db upgrade"
unbroken migrate "python manage.py migrate"
```

Then `unbroken check` shows what the new schema changes (new columns appear in the rows each request
writes) and `unbroken approve` accepts it. Tapes whose database the app creates by itself at startup don't
need this and are skipped.

## `reset`

A function that leaves the database in the same state every time. It's called with no arguments, or with
the app if it takes one, and may be `async`.

**Flask-SQLAlchemy**

```python
# myapp/devtools.py
from myapp import db
from myapp.seed import load_fixtures

def reset_db(app):
    with app.app_context():
        db.drop_all()
        db.create_all()
        load_fixtures()
```

**SQLAlchemy with PostgreSQL**

```python
def reset_db():
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE orders, customers RESTART IDENTITY CASCADE"))
        conn.execute(text("INSERT INTO customers (name) VALUES ('Asha'), ('Ved')"))
```

`RESTART IDENTITY` matters: without it, ids keep counting up between replays.

**Django**

```python
# mysite/devtools.py
from django.core.management import call_command

def reset_db():
    call_command("flush", interactive=False, verbosity=0)
    call_command("loaddata", "dev_fixtures", verbosity=0)
```

Use a database you don't mind being reset. The usual way is to point the app at a separate one with `env`:

```toml
env = { DATABASE_URL = "postgresql+psycopg://dev:dev@localhost/shop_unbroken" }
```

## `ignore`

Paths use the same notation as the reports:

```toml
ignore = [
  "body.meta.request_id",        # one field
  "body.items[*].updated_at",    # that field in every list item
  "headers.x-trace-id",          # a response header
  "body.*.etag",                 # any key at that level
  "db.audit_log",                # a whole table
  'body["weird.key"]',           # keys with dots or spaces are quoted
  'line:^<p>Server: .*</p>$',    # a regex for whole lines of HTML or text bodies
]
```

An ignored path covers everything underneath it. Noise that unbroken learns by itself goes into each tape's
`volatile` list, which uses the same notation.

## `secrets`

Tapes are meant to be committed, so API keys shouldn't end up in them:

```toml
secrets = ["STRIPE_TEST_KEY", "ADMIN_PASSWORD"]
```

Wherever a listed variable's value appears in a tape, it's stored as `${STRIPE_TEST_KEY}` and filled back in
from the environment on replay. If the variable isn't set when you replay, unbroken says so instead of
sending the placeholder.

Tokens the app issues during a recording (login tokens, session cookies) don't need this: they're only valid
for that recording and are swapped for fresh ones on replay. Do record against development accounts, not real ones.

## `env`

```toml
env = { FLASK_ENV = "development", SECRET_KEY = "unbroken-dev", PAYMENTS_URL = "http://localhost:9999" }
```

Two common uses: a fixed `SECRET_KEY` (apps that generate one at startup make every replay look different),
and pointing outgoing services at sandboxes or local fakes.
