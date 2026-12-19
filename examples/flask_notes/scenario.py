"""Drives the notes API the way a user would. Used with `unbroken record --run`."""

import json
import os
import urllib.request

BASE = os.environ.get("UNBROKEN_URL", "http://127.0.0.1:8000")


def call(method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as err:
        raw = err.read()
    return json.loads(raw) if raw.strip().startswith(b"{") else None


token = call("POST", "/login", {"username": "ved"})["token"]
call("GET", "/notes", token=token)
first = call("POST", "/notes", {"title": "Groceries", "body": "milk, eggs"}, token=token)
call("POST", "/notes", {"title": "Exam prep", "body": "OS: paging", "pinned": True}, token=token)
call("POST", "/notes", {"title": "   "}, token=token)
call("PATCH", f"/notes/{first['id']}", {"body": "milk, eggs, bread"}, token=token)
call("GET", "/notes", token=token)
call("DELETE", f"/notes/{first['id']}", token=token)
call("GET", "/notes")
