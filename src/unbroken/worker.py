"""The replay worker: a fresh Python process that imports the app and replays one tape.

Each replay gets its own process so module-level state (caches, in-memory
stores, counters) starts exactly as it did when the tape was recorded, and so
a crash or ``sys.exit`` inside the app can't take unbroken down with it.

Run as ``python -m unbroken.worker JOB.json RESULT.json``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from .appspec import detect_interface, load_object
from .config import ConfigError
from .exchange import build_response, make_exchange
from .replay import AsgiClient, Correlator, ReplayError, call_wsgi, request_parts, unhandled
from .state import Database, diff_snapshots
from .tape import unmask_secrets
from .timeequiv import format_at, now_local


class Job:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.root = Path(data["root"])
        self.mode = data.get("mode", "replay")
        self.exchanges: list[dict[str, Any]] = data.get("exchanges", [])
        self.progress = Path(data["progress"]) if data.get("progress") else None
        self.max_body = int(data.get("max_body", 262_144))
        self.max_rows = int(data.get("max_rows", 20_000))
        self.ignore_tables: list[str] = data.get("ignore_tables", [])
        self.secret_names: list[str] = data.get("secret_names", [])

    def mark(self, index: int) -> None:
        if self.progress is not None:
            self.progress.write_text(str(index), "utf-8")


def _prepare(job: Job) -> tuple[Any, str, Any, Database | None]:
    os.chdir(job.root)
    for path in reversed(job.data.get("pythonpath", [])):
        if path not in sys.path:
            sys.path.insert(0, path)
    os.environ.update(job.data.get("env", {}))
    app = load_object(job.data["app"], what="app")
    interface = detect_interface(app, job.data.get("interface"))
    reset = load_object(job.data["reset"], what="reset") if job.data.get("reset") else None
    db = Database.from_url(job.data["database"], job.root) if job.data.get("database") else None
    return app, interface, reset, db


def _reset_args(reset: Any, app: Any) -> tuple[Any, ...]:
    try:
        params = [
            p
            for p in inspect.signature(reset).parameters.values()
            if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
    except (TypeError, ValueError):
        return ()
    return (app,) if params else ()


class Replayer:
    def __init__(self, job: Job, db: Database | None) -> None:
        self.job = job
        self.db = db
        self.correlator = Correlator()
        self.before: Any = None
        self.secrets = {n: os.environ[n] for n in job.secret_names if os.environ.get(n)}

    def prepare(self, index: int, recorded: dict[str, Any]) -> dict[str, Any]:
        self.job.mark(index)
        request = unmask_secrets(recorded["request"], self.secrets, self.job.secret_names)
        request = self.correlator.apply(request)
        if self.db is not None and self.before is None:
            self.before = self.db.snapshot(self.job.ignore_tables, self.job.max_rows)
        return request

    def finish(
        self,
        recorded: dict[str, Any],
        sent: dict[str, Any],
        raw: tuple[int, list[tuple[str, str]], bytes, str | None],
        at: str,
    ) -> dict[str, Any]:
        status, headers, body, log = raw
        effects = None
        if self.db is not None:
            after = self.db.snapshot(self.job.ignore_tables, self.job.max_rows)
            effects = diff_snapshots(self.before or {}, after)
            self.before = after
        response = build_response(status, headers, body, self.job.max_body)
        app_error = log if status >= 500 else None
        exchange = make_exchange(dict(sent), response, effects, at=at, app_error=app_error)
        self.correlator.learn(recorded, exchange)
        return exchange


def run_wsgi(job: Job, app: Any, reset: Any, db: Database | None) -> list[dict[str, Any]]:
    if reset is not None:
        result = reset(*_reset_args(reset, app))
        if inspect.isawaitable(result):
            asyncio.run(_await(result))
    replayer = Replayer(job, db)
    out = []
    for index, recorded in enumerate(job.exchanges):
        sent = replayer.prepare(index, recorded)
        at = format_at(now_local())
        try:
            raw = call_wsgi(app, *request_parts(sent))
        except ReplayError:
            raise
        except Exception as exc:
            raw = unhandled(exc)
        out.append(replayer.finish(recorded, sent, raw, at))
    return out


async def run_asgi(job: Job, app: Any, reset: Any, db: Database | None) -> list[dict[str, Any]]:
    if reset is not None:
        result = reset(*_reset_args(reset, app))
        if inspect.isawaitable(result):
            await result
    client = AsgiClient(app)
    await client.startup()
    replayer = Replayer(job, db)
    out = []
    try:
        for index, recorded in enumerate(job.exchanges):
            sent = replayer.prepare(index, recorded)
            at = format_at(now_local())
            try:
                raw = await client.request(*request_parts(sent))
            except ReplayError:
                raise
            except Exception as exc:
                raw = unhandled(exc)
            out.append(replayer.finish(recorded, sent, raw, at))
    finally:
        await client.shutdown()
    return out


async def _await(awaitable: Any) -> Any:
    return await awaitable


def list_routes(app: Any, requests: list[dict[str, Any]]) -> dict[str, Any]:
    from .coverage import routes_for

    framework, routes, matches = routes_for(app, requests)
    return {"framework": framework, "routes": routes, "matches": matches}


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    job_path, result_path = Path(argv[0]), Path(argv[1])
    job = Job(json.loads(job_path.read_text("utf-8")))
    result: dict[str, Any] = {"ok": False}
    try:
        app, interface, reset, db = _prepare(job)
        result["interface"] = interface
        if job.mode == "routes":
            result.update(list_routes(app, [e["request"] for e in job.exchanges]))
        elif interface == "wsgi":
            result["exchanges"] = run_wsgi(job, app, reset, db)
        else:
            result["exchanges"] = asyncio.run(run_asgi(job, app, reset, db))
        result["ok"] = True
    except ConfigError as exc:
        result["error"] = str(exc)
    except ReplayError as exc:
        result["error"] = str(exc)
    except BaseException as exc:
        result["error"] = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ).rstrip()
    if job.progress is not None and job.progress.exists():
        result["last_index"] = int(job.progress.read_text("utf-8") or -1)
    tmp = result_path.with_suffix(".partial")
    tmp.write_text(json.dumps(result, ensure_ascii=False, default=str), "utf-8")
    os.replace(tmp, result_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
