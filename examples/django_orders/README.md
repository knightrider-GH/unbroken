# Catch a missing database write with Django

A shop has two copies of a book. Its reservation endpoint returns `{"reserved": true}`. What if it stops saving the new stock count? The customer sees the same success response, but the inventory count stays at two instead of dropping to one.

This example uses Django's ORM and WSGI interface with [unbroken](https://github.com/knightrider-GH/unbroken). It runs locally against synthetic records. It is a single-client test fixture, with no authentication or concurrent order handling.

## Run it with SQLite

Open Windows CMD in this directory. Python 3.12 is the tested version. The final command runs offline after installation.

```bat
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python demo.py
```

On Linux or macOS use `python3.12 -m venv .venv`, then `.venv/bin/python -m pip install -r requirements.txt` and `.venv/bin/python demo.py`.

Both backends should print these four checks.

```text
PASS baseline: two requests unchanged
PASS response type: HTTP 200 -> 200, changed ['body.stock']
PASS missing write: HTTP 200 -> 200, changed ['db.products']
PASS restored: two requests unchanged
```

The script fails if a replay reports the wrong request, status or changed field. A PASS for a simulated bug means the replay correctly detected it.

## How it works

1. [shop.py](shop.py) creates a product for the fixture. The reset hook sets its stock to two before recording and each replay.
2. [scenario.py](scenario.py) requests `GET /inventory/` and `POST /reserve/`. The recording server uses a free loopback port.
3. [demo.py](demo.py) runs the unbroken CLI in a temporary directory. It checks the original, then changes a number to a string in a temporary copy. It restores the original before separately removing the save call.
4. For the missing save, both the status and JSON match the recording. The database diff catches the missing update from two units to one. The script restores the source in its temporary folder, verifies a clean replay and removes the folder.

The generated SQLite configuration is equivalent to the following.

```toml
app = "shop:application"
interface = "wsgi"
reset = "shop:seed"
database = "sqlite:///orders.db"
```

## Optional PostgreSQL run

Use a local development PostgreSQL server. The example connects to the local maintenance database `postgres` over TCP on 127.0.0.1. Use a test role with permission to create databases. It creates a randomly named example database and drops only that database in a finally block. If the process is forcibly terminated, the printed database name identifies the temporary database that may remain.

Use the same Python environment as above. Replace the role and port with your local values. Leave `PGSERVICE` and `PGHOSTADDR` unset so the demo uses the loopback address.

**Windows CMD**

```bat
.venv\Scripts\python -m pip install -r requirements-postgres.txt
set PGUSER=demo
set PGPORT=5432
.venv\Scripts\python demo.py --postgres
```

**Linux or macOS**

```bash
.venv/bin/python -m pip install -r requirements-postgres.txt
PGUSER=demo PGPORT=5432 .venv/bin/python demo.py --postgres
```

Enter the local password at the hidden prompt. If `PGPASSWORD` is already set, the script uses it. The CLI configuration uses a SQLAlchemy URL with the psycopg driver. No password is written to that file. Use SQLite if you do not have a local PostgreSQL setup.

## Optional benchmark

Run `python demo.py --runs 12` or `python demo.py --postgres --runs 12` from an activated environment. The benchmark times clean CLI replays after the correctness checks. See [the measured results](RESULTS.md).

## Troubleshooting

- If `py` is unavailable, check `python --version`. With Python 3.12 available, replace `py -3.12` with `python`.
- If a port is already in use, try the demo again. It selects a new local port.
- If PostgreSQL refuses the connection, verify the server port and local test role. The SQLite example needs no database server.
- If a mutation no longer matches the code, inspect the edits specified in `demo.py`. Changing the scenario also requires updating its expected request count and change locations.
