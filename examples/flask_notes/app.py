"""A tiny notes API used in the unbroken walkthrough.

Run it normally with `flask --app app run`, or record it with `unbroken record`.
"""

import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, g, jsonify, request

DATABASE = Path(os.environ.get("NOTES_DB", Path(__file__).with_name("notes.db")))

app = Flask(__name__)
sessions: dict[str, str] = {}  # token -> username, kept in memory on purpose


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc: object) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    with sqlite3.connect(DATABASE) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                pinned INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )"""
        )


init_db()


def current_user() -> str:
    header = request.headers.get("Authorization", "")
    token = header.removeprefix("Bearer ").strip()
    user = sessions.get(token)
    if user is None:
        abort(401)
    return user


def to_json(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "body": row["body"],
        "pinned": bool(row["pinned"]),
        "created_at": row["created_at"],
    }


@app.post("/login")
def login():
    data = request.get_json(force=True)
    if not data.get("username"):
        return jsonify(error="username is required"), 400
    token = secrets.token_urlsafe(24)
    sessions[token] = data["username"]
    return jsonify(token=token, user=data["username"])


@app.get("/notes")
def list_notes():
    user = current_user()
    rows = get_db().execute(
        "SELECT * FROM notes WHERE owner = ? ORDER BY pinned DESC, id", (user,)
    ).fetchall()
    return jsonify(notes=[to_json(r) for r in rows], count=len(rows))


@app.post("/notes")
def create_note():
    user = current_user()
    data = request.get_json(force=True)
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify(error="title is required"), 422
    db = get_db()
    cur = db.execute(
        "INSERT INTO notes (owner, title, body, pinned, created_at) VALUES (?, ?, ?, ?, ?)",
        (user, title, data.get("body", ""), int(bool(data.get("pinned"))), datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    row = db.execute("SELECT * FROM notes WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(to_json(row)), 201


@app.patch("/notes/<int:note_id>")
def update_note(note_id: int):
    user = current_user()
    db = get_db()
    row = db.execute("SELECT * FROM notes WHERE id = ? AND owner = ?", (note_id, user)).fetchone()
    if row is None:
        abort(404)
    data = request.get_json(force=True)
    db.execute(
        "UPDATE notes SET title = ?, body = ?, pinned = ? WHERE id = ?",
        (
            data.get("title", row["title"]),
            data.get("body", row["body"]),
            int(bool(data.get("pinned", row["pinned"]))),
            note_id,
        ),
    )
    db.commit()
    return jsonify(to_json(db.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()))


@app.delete("/notes/<int:note_id>")
def delete_note(note_id: int):
    user = current_user()
    db = get_db()
    deleted = db.execute("DELETE FROM notes WHERE id = ? AND owner = ?", (note_id, user)).rowcount
    db.commit()
    if not deleted:
        abort(404)
    return "", 204
