from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def json(self) -> dict:
        return json.loads(self.out)


class Project:
    """A throwaway project folder with an app, settings and a CLI runner."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, name: str, content: str) -> Path:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(content).lstrip(), "utf-8")
        return target

    def settings(self, **values: object) -> None:
        lines = ["[tool.unbroken]"]
        for key, value in values.items():
            lines.append(
                f"{key} = {json.dumps(value)}"
                if not isinstance(value, dict)
                else _inline_table(key, value)
            )
        self.write("pyproject.toml", "\n".join(lines) + "\n")

    def run(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
        timeout: float = 120,
    ) -> Result:
        full_env = os.environ.copy()
        full_env["COLUMNS"] = "200"
        full_env.pop("GITHUB_STEP_SUMMARY", None)
        if env:
            full_env.update(env)
        proc = subprocess.run(
            [sys.executable, "-m", "unbroken", *args],
            cwd=self.path,
            env=full_env,
            capture_output=True,
            text=True,
                        input=stdin if stdin is not None else "",
            timeout=timeout,
        )
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def record(
        self, name: str, script: str, *extra: str, env: dict[str, str] | None = None
    ) -> Result:
        self.write("drive.py", script)
        return self.run(
            "record",
            name,
            "--port",
            str(free_port()),
            "--run",
            f'"{sys.executable}" drive.py',
            *extra,
            env=env,
        )

    def tape(self, name: str) -> dict:
        return json.loads((self.path / ".unbroken" / "tapes" / f"{name}.json").read_text("utf-8"))


def _inline_table(key: str, value: dict) -> str:
    inner = ", ".join(f"{k} = {json.dumps(v)}" for k, v in value.items())
    return f"{key} = {{ {inner} }}"


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


# A small HTTP client for drive scripts, pasted into each one.
CLIENT = """
import json, os, urllib.request, urllib.error
BASE = os.environ["UNBROKEN_URL"]

def call(method, path, body=None, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req) as resp:
            payload = resp.read()
            ctype = resp.headers.get("content-type", "")
    except urllib.error.HTTPError as err:
        payload = err.read()
        ctype = err.headers.get("content-type", "")
    if "json" in ctype and payload:
        return json.loads(payload)
    return payload.decode("utf-8", "replace")
"""
