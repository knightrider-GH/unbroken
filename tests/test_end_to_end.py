"""Full runs of the command line against small real apps (Flask, FastAPI, Django-free WSGI)."""

from __future__ import annotations

import json
import sqlite3
import sys

import pytest

from .conftest import CLIENT

FLASK_APP = """
import os, secrets, sqlite3
from datetime import datetime, timezone
from flask import Flask, abort, jsonify, request

DB = "todo.db"
app = Flask(__name__)
tokens = {}

with sqlite3.connect(DB) as conn:
    conn.execute("CREATE TABLE IF NOT EXISTS todos (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, done INTEGER, created_at TEXT)")

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def user():
    token = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if token not in tokens:
        abort(401)
    return tokens[token]

def as_json(r):
    return {"id": r["id"], "title": r["title"], "done": bool(r["done"]), "created_at": r["created_at"]}

@app.post("/login")
def login():
    token = secrets.token_hex(16)
    tokens[token] = request.json["name"]
    return {"token": token}

@app.get("/todos")
def todos():
    user()
    with db() as conn:
        rows = conn.execute("SELECT * FROM todos ORDER BY id").fetchall()
    return {"todos": [as_json(r) for r in rows], "total": len(rows)}

@app.post("/todos")
def add():
    user()
    title = request.json.get("title", "").strip()
    if not title:
        return {"error": "title required"}, 422
    with db() as conn:
        cur = conn.execute("INSERT INTO todos (title, done, created_at) VALUES (?, 0, ?)", (title, datetime.now(timezone.utc).isoformat()))
        row = conn.execute("SELECT * FROM todos WHERE id = ?", (cur.lastrowid,)).fetchone()
    return as_json(row), 201

@app.post("/todos/<int:todo_id>/done")
def finish(todo_id):
    user()
    with db() as conn:
        n = conn.execute("UPDATE todos SET done = 1 WHERE id = ?", (todo_id,)).rowcount
    if not n:
        abort(404)
    return {"ok": True}
"""

FLASK_DRIVE = (
    CLIENT
    + """
token = call("POST", "/login", {"name": "ved"})["token"]
auth = {"Authorization": "Bearer " + token}
call("GET", "/todos", headers=auth)
first = call("POST", "/todos", {"title": "write tests"}, headers=auth)
call("POST", "/todos", {"title": "  "}, headers=auth)
call("POST", f"/todos/{first['id']}/done", headers=auth)
call("GET", "/todos", headers=auth)
call("GET", "/todos")
"""
)


@pytest.fixture
def flask_project(project):
    project.write("app.py", FLASK_APP)
    project.settings(app="app:app", database="sqlite:///todo.db")
    result = project.record("main", FLASK_DRIVE)
    assert result.code == 0, result.out + result.err
    return project


def test_record_settles_and_check_passes(flask_project):
    tape = flask_project.tape("main")
    assert tape["settled"] is True
    assert len(tape["exchanges"]) == 7
    assert tape["volatile"] == ["body.token"]
    assert tape["exchanges"][2]["db"]["todos"]["added"][0]["title"] == "write tests"
    result = flask_project.run("check")
    assert result.code == 0, result.out + result.err
    assert "all unchanged" in result.out


def test_unsettled_tape_says_how_to_finish(flask_project):
    # What a recording stopped before settling leaves behind.
    path = flask_project.path / ".unbroken" / "tapes" / "main.json"
    tape = flask_project.tape("main")
    tape["settled"] = False
    path.write_text(json.dumps(tape), "utf-8")
    check = flask_project.run("check")
    assert check.code == 2
    assert "Recording stopped before this tape was settled" in check.out
    assert "unbroken settle main" in check.out
    assert flask_project.run("settle", "main").code == 0
    assert flask_project.run("check").code == 0


def test_check_reports_regressions(flask_project):
    app = (flask_project.path / "app.py").read_text()
    app = app.replace('"done": bool(r["done"])', '"done": r["done"]')
    app = app.replace(
        'return {"error": "title required"}, 422', 'return {"error": "title required"}, 400'
    )
    app = app.replace("UPDATE todos SET done = 1", "UPDATE todos SET done = 0")
    (flask_project.path / "app.py").write_text(app)

    result = flask_project.run("check", "--format", "json")
    assert result.code == 1
    report = result.json
    changed = {c["index"]: c for c in report["tapes"][0]["changed"]}
    assert changed[3]["changes"][0] == {
        "path": "body.done",
        "kind": "changed",
        "before": False,
        "after": 0,
    }
    assert changed[4]["status"] == {"before": 422, "after": 400}
    assert changed[5]["changes"][0]["path"] == "db.todos"
    text = flask_project.run("check")
    assert "boolean became integer" in text.out
    assert "unbroken approve" in text.out


def test_approve_makes_the_new_behaviour_the_baseline(flask_project):
    app = (
        (flask_project.path / "app.py")
        .read_text()
        .replace('"total": len(rows)', '"count": len(rows)')
    )
    (flask_project.path / "app.py").write_text(app)
    assert flask_project.run("check").code == 1
    refused = flask_project.run("approve")
    assert refused.code == 2 and "--yes" in refused.err
    approved = flask_project.run("approve", "--yes")
    assert approved.code == 0, approved.out + approved.err
    assert "Updated main" in approved.out
    assert flask_project.run("check").code == 0
    assert flask_project.tape("main")["exchanges"][1]["response"]["body"] == {
        "todos": [],
        "count": 0,
    }


def test_the_developers_database_is_left_alone(flask_project):
    conn = sqlite3.connect(flask_project.path / "todo.db")
    conn.execute("INSERT INTO todos (title, done, created_at) VALUES ('mine', 0, 'x')")
    conn.commit()
    before = conn.execute("SELECT * FROM todos ORDER BY id").fetchall()
    conn.close()
    assert flask_project.run("check").code == 0
    after = (
        sqlite3.connect(flask_project.path / "todo.db")
        .execute("SELECT * FROM todos ORDER BY id")
        .fetchall()
    )
    assert after == before


def test_crashes_are_reported_with_location(flask_project):
    app = (
        (flask_project.path / "app.py")
        .read_text()
        .replace(
            '    title = request.json.get("title", "").strip()\n',
            '    title = request.json.get("title", "").strip()\n    1 / 0\n',
        )
    )
    (flask_project.path / "app.py").write_text(app)
    result = flask_project.run("check")
    assert result.code == 1
    assert "ZeroDivisionError" in result.out
    assert "app.py:" in result.out


def test_markdown_and_agent_output(flask_project):
    app = (
        (flask_project.path / "app.py")
        .read_text()
        .replace('"total": len(rows)', '"count": len(rows)')
    )
    (flask_project.path / "app.py").write_text(app)
    md = flask_project.run("check", "--format", "markdown")
    assert md.code == 1
    assert "### unbroken: 1 tape changed" in md.out
    assert "| `body.total` | removed (was 0) |" in md.out
    agent = flask_project.run("check", "--format", "agent")
    assert "[main #2] GET /todos" in agent.out
    assert "Do not edit files in the .unbroken/ folder" in agent.out


def test_github_step_summary(flask_project, tmp_path):
    summary = tmp_path / "summary.md"
    result = flask_project.run("check", env={"GITHUB_STEP_SUMMARY": str(summary)})
    assert result.code == 0
    assert "no behaviour changes" in summary.read_text()


def test_list_show_and_coverage(flask_project):
    listed = flask_project.run("list")
    assert "main" in listed.out and "7 requests" in listed.out and "sqlite seed" in listed.out
    shown = flask_project.run("show", "main")
    assert "POST /todos" in shown.out and "db: todos +1" in shown.out
    one = flask_project.run("show", "main", "1")
    assert json.loads(one.out)["request"]["path"] == "/login"
    cov = flask_project.run("coverage")
    assert "4 of 4 routes covered" in cov.out


def test_claude_hook_blocks_once_then_steps_aside(flask_project):
    assert flask_project.run("hook", "install", "--shared").code == 0
    settings = json.loads((flask_project.path / ".claude" / "settings.json").read_text())
    assert settings["hooks"]["Stop"][0]["hooks"][0]["command"] == "unbroken check --hook"

    ok = flask_project.run("check", "--hook", stdin=json.dumps({"stop_hook_active": False}))
    assert ok.code == 0 and ok.err == ""

    app = (
        (flask_project.path / "app.py")
        .read_text()
        .replace('"total": len(rows)', '"count": len(rows)')
    )
    (flask_project.path / "app.py").write_text(app)
    blocked = flask_project.run("check", "--hook", stdin=json.dumps({"stop_hook_active": False}))
    assert blocked.code == 2
    assert "body.total" in blocked.err
    again = flask_project.run("check", "--hook", stdin=json.dumps({"stop_hook_active": True}))
    assert again.code == 0


def test_recording_over_an_existing_tape_needs_force(flask_project):
    result = flask_project.record("main", FLASK_DRIVE)
    assert result.code == 2 and "--force" in result.err
    forced = flask_project.record("main", FLASK_DRIVE, "--force")
    assert forced.code == 0, forced.out + forced.err


def test_python_api(flask_project, monkeypatch):
    monkeypatch.syspath_prepend(str(flask_project.path))
    import unbroken

    report = unbroken.check(project=flask_project.path)
    assert report.ok, report.text()


# ---------------------------------------------------------------- FastAPI

FASTAPI_APP = """
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy import create_engine, text

engine = create_engine("sqlite:///shop.db")

@asynccontextmanager
async def lifespan(app):
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, item TEXT, qty INTEGER, created_at TEXT)"))
    app.state.started = "yes"
    yield

app = FastAPI(lifespan=lifespan)

class OrderIn(BaseModel):
    item: str
    qty: int

@app.post("/orders", status_code=201)
async def create(order: OrderIn):
    if order.qty <= 0:
        raise HTTPException(422, "qty must be positive")
    oid = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO orders VALUES (:i, :item, :q, :c)"), {"i": oid, "item": order.item, "q": order.qty, "c": now.isoformat()})
    return {"id": oid, "item": order.item, "qty": order.qty, "deliver_by": (now + timedelta(days=3)).date().isoformat()}

@app.get("/orders/{oid}")
async def read(oid: str):
    with engine.begin() as conn:
        row = conn.execute(text("SELECT id, item, qty FROM orders WHERE id = :i"), {"i": oid}).fetchone()
    if row is None:
        raise HTTPException(404, "no such order")
    return {"id": row[0], "item": row[1], "qty": row[2]}

@app.get("/health")
async def health():
    return {"started": app.state.started}
"""

FASTAPI_DRIVE = (
    CLIENT
    + """
call("GET", "/health")
order = call("POST", "/orders", {"item": "pen", "qty": 2})
call("GET", "/orders/" + order["id"])
call("POST", "/orders", {"item": "pen", "qty": 0})
call("GET", "/orders/nope")
"""
)


@pytest.fixture
def fastapi_project(project):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    project.write("shop.py", FASTAPI_APP)
    project.settings(app="shop:app", database="sqlite:///shop.db")
    result = project.record("orders", FASTAPI_DRIVE)
    assert result.code == 0, result.out + result.err
    return project


def test_fastapi_random_ids_and_dates_are_handled(fastapi_project):
    tape = fastapi_project.tape("orders")
    assert "body.id" in tape["volatile"]
    assert tape["exchanges"][2]["request"]["path"].startswith("/orders/")
    result = fastapi_project.run("check")
    assert result.code == 0, result.out + result.err


def test_fastapi_regression_and_crash(fastapi_project):
    app = (fastapi_project.path / "shop.py").read_text()
    app = app.replace(
        'raise HTTPException(404, "no such order")', 'raise HTTPException(410, "gone")'
    )
    app = app.replace(
        'return {"id": oid, "item": order.item',
        'raise RuntimeError("payment service down")\n    return {"id": oid, "item": order.item',
    )
    (fastapi_project.path / "shop.py").write_text(app)
    result = fastapi_project.run("check", "--format", "json")
    assert result.code == 1
    changed = {c["index"]: c for c in result.json["tapes"][0]["changed"]}
    assert changed[2]["status"] == {"before": 201, "after": 500}
    assert "payment service down" in changed[2]["app_error"]
    assert changed[5]["status"] == {"before": 404, "after": 410}


# ---------------------------------------------------------------- HTML pages, learned noise

HTML_APP = '''
import secrets
from datetime import datetime
from flask import Flask
app = Flask(__name__)

@app.get("/form")
def form():
    return f"""<html>
<body>
<p>Rendered at {datetime.now().isoformat()}</p>
<form method="post">
  <input type="hidden" name="csrf_token" value="{secrets.token_urlsafe(32)}">
  <input name="title">
  <button>Save</button>
</form>
</body>
</html>"""
'''


def test_html_tokens_are_learned_but_real_edits_are_caught(project):
    project.write("app.py", HTML_APP)
    project.settings(app="app:app")
    recorded = project.record("form", CLIENT + 'call("GET", "/form")\n')
    assert recorded.code == 0, recorded.out + recorded.err
    tape = project.tape("form")
    assert any(p.startswith("line:") for p in tape["volatile"])
    assert project.run("check").code == 0
    (project.path / "app.py").write_text(
        HTML_APP.replace("<button>Save</button>", "<button>Submit</button>")
    )
    result = project.run("check")
    assert result.code == 1
    assert "+   <button>Submit</button>" in result.out


# ---------------------------------------------------------------- setup problems

DRIFT_APP = """
from pathlib import Path
from flask import Flask
app = Flask(__name__)

@app.get("/plan")
def plan():
    return {"plan": Path("plan.txt").read_text().strip()}
"""


def test_replays_that_disagree_with_the_recording_are_flagged(project):
    project.write("app.py", DRIFT_APP)
    project.write("plan.txt", "free")
    project.settings(app="app:app")
    drive = CLIENT + 'call("GET", "/plan")\nopen("plan.txt", "w").write("pro")\n'
    result = project.record("plan", drive)
    assert result.code == 2
    assert "doesn't replay reliably" in result.out
    assert project.tape("plan")["settled"] is False
    check = project.run("check")
    assert (
        check.code == 2 and "never settled" not in check.out and "unbroken settle plan" in check.out
    )
    lenient = project.run("settle", "plan", "--lenient")
    assert lenient.code == 0, lenient.out
    assert project.run("check").code == 0


def test_import_errors_are_shown_clearly(project):
    project.write(
        "app.py",
        "from flask import Flask\napp = Flask(__name__)\n@app.get('/')\ndef i():\n    return 'hi'\n",
    )
    project.settings(app="app:app")
    assert project.record("t", CLIENT + 'call("GET", "/")\n').code == 0
    project.write("app.py", "import does_not_exist\n")
    result = project.run("check")
    assert result.code == 2
    assert "does_not_exist" in result.out


def test_no_settings_gives_a_hint(project):
    result = project.run("check")
    assert result.code == 2
    assert "unbroken init" in result.err


def test_wrong_attribute_lists_candidates(project):
    project.write("app.py", "from flask import Flask\nserver = Flask(__name__)\n")
    project.settings(app="app:app")
    result = project.record("x", CLIENT)
    assert result.code == 2
    assert "server" in result.err


# ---------------------------------------------------------------- secrets and reset hooks

SECRET_APP = """
import os
from flask import Flask, request
app = Flask(__name__)

@app.get("/data")
def data():
    if request.headers.get("X-Api-Key") != os.environ["API_KEY"]:
        return {"error": "bad key"}, 403
    return {"data": [1, 2, 3]}
"""


def test_secrets_are_masked_in_tapes(project):
    project.write("app.py", SECRET_APP)
    project.settings(app="app:app", secrets=["API_KEY"])
    env = {"API_KEY": "sk-live-1234567890"}
    drive = CLIENT + 'call("GET", "/data", headers={"X-Api-Key": os.environ["API_KEY"]})\n'
    assert project.record("data", drive, env=env).code == 0
    raw = (project.path / ".unbroken" / "tapes" / "data.json").read_text()
    assert "sk-live-1234567890" not in raw and "${API_KEY}" in raw
    assert project.run("check", env=env).code == 0
    missing = project.run("check", env={"API_KEY": ""})
    assert missing.code == 2 and "API_KEY" in missing.out


RESET_APP = """
from flask import Flask, request
from sqlalchemy import create_engine, text
engine = create_engine("sqlite:///data.db")
app = Flask(__name__)

def reset_db():
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS items"))
        conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("INSERT INTO items (name) VALUES ('seeded')"))

@app.post("/items")
def add():
    with engine.begin() as conn:
        new_id = conn.execute(text("INSERT INTO items (name) VALUES (:n)"), {"n": request.json["name"]}).lastrowid
    return {"id": new_id}, 201

@app.get("/items")
def items():
    with engine.begin() as conn:
        return {"items": [dict(r._mapping) for r in conn.execute(text("SELECT * FROM items ORDER BY id"))]}
"""


def test_reset_hook_is_used_for_record_and_replay(project):
    pytest.importorskip("sqlalchemy")
    project.write("app.py", RESET_APP)
    project.settings(app="app:app", database="sqlite:///data.db", reset="app:reset_db")
    drive = CLIENT + 'call("POST", "/items", {"name": "a"})\ncall("GET", "/items")\n'
    result = project.record("items", drive)
    assert result.code == 0, result.out + result.err
    tape = project.tape("items")
    assert tape["state"]["kind"] == "reset"
    assert tape["exchanges"][1]["response"]["body"]["items"][0]["name"] == "seeded"
    assert project.run("check").code == 0


def test_record_with_failing_command_still_saves(project):
    project.write(
        "app.py",
        "from flask import Flask\napp = Flask(__name__)\n@app.get('/')\ndef i():\n    return 'hi'\n",
    )
    project.settings(app="app:app")
    result = project.record("t", CLIENT + 'call("GET", "/")\nraise SystemExit(3)\n')
    assert result.code == 0
    assert "exited with code 3" in result.out


def test_nothing_recorded(project):
    project.write("app.py", "from flask import Flask\napp = Flask(__name__)\n")
    project.settings(app="app:app")
    result = project.record("empty", "pass\n")
    assert result.code == 0
    assert "Nothing was recorded" in result.out
    assert not (project.path / ".unbroken" / "tapes" / "empty.json").exists()


def test_init_detects_app_and_database(project):
    project.write("app.py", "from flask import Flask\napp = Flask(__name__)\n")
    sqlite3.connect(project.path / "dev.db").execute("CREATE TABLE t (x)").connection.commit()
    result = project.run("init", "--yes")
    assert result.code == 0, result.err
    text = (project.path / "unbroken.toml").read_text()
    assert 'app = "app:app"' in text and 'database = "sqlite:///dev.db"' in text
    assert ".unbroken/tmp/" in (project.path / ".gitignore").read_text()
    assert "already set up" in project.run("init", "--yes").out


def test_version():
    import subprocess

    out = subprocess.run(
        [sys.executable, "-m", "unbroken", "--version"], capture_output=True, text=True
    )
    assert "unbroken" in out.stdout


# ---------------------------------------------------------------- CSRF-protected forms

CSRF_APP = '''
import secrets
from flask import Flask, request, session
app = Flask(__name__)
app.secret_key = "fixed-dev-key"

@app.get("/new")
def new():
    session["csrf"] = secrets.token_urlsafe(24)
    return f"""<form method="post">
  <input type="hidden" name="csrf_token" value="{session['csrf']}">
  <input name="title">
</form>"""

@app.post("/new")
def create():
    if request.form.get("csrf_token") != session.get("csrf"):
        return "bad csrf token", 400
    return "created " + request.form["title"], 201
'''

CSRF_DRIVE = """
import http.cookiejar, os, re, urllib.parse, urllib.request
BASE = os.environ["UNBROKEN_URL"]
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
page = opener.open(BASE + "/new").read().decode()
token = re.search(r'value="([^"]+)"', page).group(1)
data = urllib.parse.urlencode({"csrf_token": token, "title": "hello"}).encode()
print(opener.open(BASE + "/new", data=data).status)
"""


def test_csrf_tokens_and_session_cookies_are_carried_forward(project):
    project.write("app.py", CSRF_APP)
    project.settings(app="app:app")
    result = project.record("form", CSRF_DRIVE)
    assert result.code == 0, result.out + result.err
    tape = project.tape("form")
    assert [e["response"]["status"] for e in tape["exchanges"]] == [200, 201]
    check = project.run("check")
    assert check.code == 0, check.out


def test_migrate_updates_seeds(project):
    project.write("app.py", FLASK_APP)
    project.settings(app="app:app", database="sqlite:///todo.db")
    conn = sqlite3.connect(project.path / "todo.db")
    conn.execute(
        "CREATE TABLE todos (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, done INTEGER, created_at TEXT)"
    )
    conn.commit()
    conn.close()
    assert project.record("main", FLASK_DRIVE).code == 0
    project.write(
        "add_column.py",
        'import sqlite3\nc = sqlite3.connect("todo.db")\nc.execute("ALTER TABLE todos ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")\nc.commit()\n',
    )
    result = project.run("migrate", f'"{sys.executable}" add_column.py')
    assert result.code == 0, result.out + result.err
    assert "seed updated" in result.out
    seed = (project.path / ".unbroken" / "seeds" / "main.sql").read_text()
    assert "priority" in seed
    check = project.run("check")
    assert check.code == 1
    assert "priority" in check.out
    failing = project.run("migrate", f'"{sys.executable}" -c "raise SystemExit(4)"')
    assert failing.code == 2 and "exit 4" in failing.out


def test_migrate_skips_databases_the_app_creates(flask_project):
    result = flask_project.run("migrate", "echo hi")
    assert result.code == 0
    assert "skipped" in result.out


def test_an_empty_forced_recording_keeps_the_old_tape(flask_project):
    before = flask_project.tape("main")
    seed = (flask_project.path / ".unbroken" / "seeds" / "main.sql").read_text()
    result = flask_project.record("main", "pass\n", "--force")
    assert result.code == 0
    assert "Nothing was recorded" in result.out
    assert flask_project.tape("main") == before
    assert (flask_project.path / ".unbroken" / "seeds" / "main.sql").read_text() == seed
    assert flask_project.run("check").code == 0
