"""Recording: run the app behind a thin middleware and write every exchange to a tape.

Requests are handled one at a time while recording, so each request's
database changes can be told apart from the next one's.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import inspect
import io
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from rich.console import Console
from rich.text import Text

from .appspec import describe_app, detect_interface, load_object
from .config import Config, ConfigError, validate_tape_name
from .exchange import build_request, build_response, describe_request, make_exchange
from .state import (
    Database,
    SqliteDatabase,
    diff_snapshots,
    recover_interrupted,
    skipped_tables,
    summarize_effects,
)
from .tape import Tape, save_tape
from .timeequiv import format_at, now_local

log = logging.getLogger("unbroken")


class Recorder:
    def __init__(self, config: Config, tape: Tape, db: Database | None, console: Console) -> None:
        self.config = config
        self.tape = tape
        self.db = db
        self.console = console
        self.before: Any = None
        self.lock = threading.Lock()
        self._alock: asyncio.Lock | None = None
        self.skipped: list[str] = []
        self.warned_tables = False
        self.reset_done = False
        self.pending_seed: tuple[Path, Path] | None = None

    # -- helpers ------------------------------------------------------------

    def wanted(self, path: str) -> bool:
        return not any(fnmatch.fnmatchcase(path, pattern) for pattern in self.config.exclude)

    def _snapshot(self) -> Any:
        if self.db is None:
            return None
        snap = self.db.snapshot(self.config.ignore_tables, self.config.max_rows)
        if not self.warned_tables:
            big = skipped_tables(snap)
            if big:
                self.warned_tables = True
                names = ", ".join(f"{n} ({c} rows)" for n, c in big)
                self.console.print(
                    Text(
                        f"  note: not tracking {names}: more than max_rows={self.config.max_rows}.",
                        style="yellow",
                    )
                )
        return snap

    def begin(self) -> None:
        if self.db is not None and self.before is None:
            self.before = self._snapshot()

    def finish(
        self,
        request: dict[str, Any],
        status: int,
        headers: list[tuple[str, str]],
        body: bytes,
        at: str,
    ) -> None:
        effects = None
        if self.db is not None:
            after = self._snapshot()
            effects = diff_snapshots(self.before or {}, after)
            self.before = after
        response = build_response(status, headers, body, self.config.max_body)
        exchange = make_exchange(request, response, effects, at=at)
        self.tape.exchanges.append(exchange)
        if self.pending_seed is not None:
            pending, final = self.pending_seed
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(pending, final)
            self.pending_seed = None
        save_tape(self.config, self.tape)
        self._echo(exchange)

    def _echo(self, exchange: dict[str, Any]) -> None:
        status = exchange["response"]["status"]
        colour = "green" if status < 400 else "yellow" if status < 500 else "red"
        line = Text.assemble(
            "  ",
            (f"{len(self.tape.exchanges):>3} ", "dim"),
            (describe_request(exchange["request"]), "bold"),
            "  ",
            (str(status), colour),
        )
        effects = summarize_effects(exchange.get("db"))
        if effects:
            line.append(f"   db: {effects}", style="cyan")
        self.console.print(line, overflow="ellipsis", no_wrap=True)

    def skip(self, what: str, reason: str) -> None:
        self.skipped.append(f"{what} ({reason})")
        self.console.print(Text(f"      {what}  not recorded: {reason}", style="dim"))

    # -- WSGI ---------------------------------------------------------------

    def wsgi(self, app: Callable[..., Any]) -> Callable[..., Any]:
        def middleware(
            environ: dict[str, Any], start_response: Callable[..., Any]
        ) -> Iterable[bytes]:
            raw_uri = environ.get("RAW_URI") or environ.get("REQUEST_URI")
            if raw_uri:
                if raw_uri.startswith(("http://", "https://")):  # absolute-form request target
                    parts = urlsplit(raw_uri)
                    raw_path, query = parts.path or "/", parts.query
                else:
                    raw_path, _, query = raw_uri.partition("?")
            else:
                path_info = (environ.get("SCRIPT_NAME", "") + environ.get("PATH_INFO", "")).encode(
                    "latin-1"
                )
                raw_path = quote(path_info, safe="/;=@,:!$&'()*+~")
                query = environ.get("QUERY_STRING", "")
            if not self.wanted(raw_path):
                return app(environ, start_response)

            self.lock.acquire()
            locked = True
            try:
                body = _read_wsgi_body(environ)
                environ["wsgi.input"] = io.BytesIO(body)
                environ.pop("HTTP_ACCEPT_ENCODING", None)
                pairs = _wsgi_headers(environ)
                request = build_request(
                    environ.get("REQUEST_METHOD", "GET"),
                    environ.get("wsgi.url_scheme", "http"),
                    raw_path,
                    query,
                    pairs,
                    body,
                )
                self.begin()
                at = format_at(now_local())
                captured: dict[str, Any] = {}
                written: list[bytes] = []

                def capture_start(
                    status: str, headers: list[tuple[str, str]], exc_info: Any = None
                ) -> Callable[[bytes], Any]:
                    captured["status"] = status
                    captured["headers"] = list(headers)
                    write = (
                        start_response(status, headers, exc_info)
                        if exc_info
                        else start_response(status, headers)
                    )

                    def tee(data: bytes) -> Any:
                        written.append(data)
                        return write(data)

                    return tee

                try:
                    result = app(environ, capture_start)
                except Exception as exc:
                    self.skip(describe_request(request), f"the app raised {type(exc).__name__}")
                    raise
                headers = captured.get("headers", [])
                ctype = next((v for k, v in headers if k.lower() == "content-type"), "")
                if "text/event-stream" in ctype.lower():
                    self.skip(describe_request(request), "streaming response")
                    self.lock.release()
                    locked = False
                    return result
                chunks: list[bytes] = []
                try:
                    for chunk in result:
                        chunks.append(chunk)
                finally:
                    close = getattr(result, "close", None)
                    if close is not None:
                        close()
                status = int(str(captured.get("status", "500")).split(" ", 1)[0])
                self.finish(
                    request, status, captured.get("headers", []), b"".join(written + chunks), at
                )
                return chunks
            finally:
                if locked:
                    self.lock.release()

        return middleware

    # -- ASGI ---------------------------------------------------------------

    def asgi(
        self, app: Callable[..., Any], reset: Callable[..., Any] | None = None, app_obj: Any = None
    ) -> Callable[..., Any]:
        async def middleware(
            scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]
        ) -> None:
            if scope["type"] == "lifespan":
                if reset is None:
                    await app(scope, receive, send)
                    return
                ran = False

                async def lifespan_receive() -> dict[str, Any]:
                    nonlocal ran
                    message = await receive()
                    if message["type"] == "lifespan.startup" and not ran:
                        ran = True
                        if not self.reset_done:
                            self.reset_done = True
                            await _call_reset(reset, app_obj)
                    return message

                await app(scope, lifespan_receive, send)
                return
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            raw = scope.get("raw_path")
            raw_path = (
                raw.decode("latin-1")
                if raw
                else quote(scope.get("path", "/"), safe="/;=@,:!$&'()*+~")
            )
            raw_path = raw_path.split("?", 1)[0]
            if not self.wanted(raw_path):
                await app(scope, receive, send)
                return
            if self._alock is None:
                self._alock = asyncio.Lock()
            lock = self._alock
            await lock.acquire()
            held = True
            try:
                if reset is not None and not self.reset_done:
                    # The app doesn't speak lifespan, so the hook didn't run at startup.
                    self.reset_done = True
                    await _call_reset(reset, app_obj)
                chunks: list[bytes] = []
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body", False):
                        break
                body = b"".join(chunks)
                delivered = False

                async def replay_receive() -> dict[str, Any]:
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    return await receive()

                headers_in = [
                    (k, v) for k, v in scope.get("headers", []) if k.lower() != b"accept-encoding"
                ]
                inner_scope = dict(scope)
                inner_scope["headers"] = headers_in
                pairs = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in headers_in]
                request = build_request(
                    scope.get("method", "GET"),
                    scope.get("scheme", "http"),
                    raw_path,
                    scope.get("query_string", b"").decode("latin-1"),
                    pairs,
                    body,
                )
                self.begin()
                at = format_at(now_local())
                status = 500
                headers_out: list[tuple[str, str]] = []
                out: list[bytes] = []
                streaming = False

                async def tee_send(message: dict[str, Any]) -> None:
                    nonlocal status, streaming, held
                    if message["type"] == "http.response.start":
                        status = int(message["status"])
                        headers_out.extend(
                            (bytes(k).decode("latin-1"), bytes(v).decode("latin-1"))
                            for k, v in message.get("headers", [])
                        )
                        ctype = next((v for k, v in headers_out if k.lower() == "content-type"), "")
                        if "text/event-stream" in ctype.lower() and held:
                            streaming = True
                            self.skip(describe_request(request), "streaming response")
                            held = False
                            lock.release()
                    elif message["type"] == "http.response.body" and not streaming:
                        out.append(bytes(message.get("body", b"")))
                    await send(message)

                try:
                    await app(inner_scope, replay_receive, tee_send)
                except Exception:
                    # Starlette sends its 500 page and then re-raises: keep the 500 in the tape.
                    if headers_out and not streaming:
                        self.finish(request, status, headers_out, b"".join(out), at)
                    raise
                if not streaming:
                    self.finish(request, status, headers_out, b"".join(out), at)
            finally:
                if held:
                    lock.release()

        return middleware


def _reset_args(reset: Callable[..., Any], app: Any) -> tuple[Any, ...]:
    params = []
    with contextlib.suppress(TypeError, ValueError):
        params = [
            p
            for p in inspect.signature(reset).parameters.values()
            if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
    return (app,) if params else ()


async def _call_reset(reset: Callable[..., Any], app: Any) -> None:
    result = reset(*_reset_args(reset, app))
    if inspect.isawaitable(result):
        await result


def _call_reset_sync(reset: Callable[..., Any], app: Any) -> None:
    result = reset(*_reset_args(reset, app))
    if inspect.isawaitable(result):

        async def wait() -> None:
            await result

        asyncio.run(wait())


def _read_wsgi_body(environ: dict[str, Any]) -> bytes:
    stream = environ.get("wsgi.input")
    if stream is None:
        return b""
    length = environ.get("CONTENT_LENGTH")
    if length and str(length).strip().isdigit():
        return stream.read(int(length)) if int(length) else b""
    if environ.get("wsgi.input_terminated"):
        return stream.read()
    return b""


def _wsgi_headers(environ: dict[str, Any]) -> list[tuple[str, str]]:
    pairs = []
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            pairs.append((key[5:].replace("_", "-").lower(), value))
        elif key == "CONTENT_TYPE" and value:
            pairs.append(("content-type", value))
    return pairs


# ---------------------------------------------------------------- serving


def _port_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _wait_for_port(host: str, port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    target = "127.0.0.1" if host in ("0.0.0.0", "") else "::1" if host == "::" else host
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((target, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _interrupt_on_signals() -> Callable[[], None]:
    """Make Ctrl+C, Ctrl+Break (Windows) and `kill` stop the server cleanly, even if the shell ignored SIGINT."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    previous = {}
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            previous[sig] = signal.signal(sig, stop)

    def restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return restore


class _Server:
    """A small wrapper giving WSGI and ASGI servers the same start/stop interface."""

    def __init__(self, interface: str, app: Callable[..., Any], host: str, port: int) -> None:
        self.interface = interface
        self.host = host
        self.port = port
        if interface == "asgi":
            try:
                import uvicorn
            except ImportError:
                raise ConfigError(
                    "Recording an ASGI app (FastAPI, Starlette, ...) needs uvicorn.\n"
                    "Install it with: pip install 'unbroken[asgi]'"
                ) from None
            config = uvicorn.Config(
                app, host=host, port=port, log_level="warning", access_log=False, lifespan="auto"
            )
            self._uvicorn = uvicorn.Server(config)
        else:
            self._wsgi = _make_wsgi_server(app, host, port)

    def serve_forever(self) -> None:
        if self.interface == "asgi":
            self._uvicorn.run()
        else:
            restore = _interrupt_on_signals()
            try:
                self._wsgi.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                restore()
                self._wsgi.server_close()

    def stop(self) -> None:
        if self.interface == "asgi":
            self._uvicorn.should_exit = True
        else:
            self._wsgi.shutdown()


def _make_wsgi_server(app: Callable[..., Any], host: str, port: int) -> Any:
    try:
        from werkzeug.serving import make_server

        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        return make_server(host, port, app, threaded=False)
    except ImportError:
        from wsgiref.simple_server import WSGIRequestHandler
        from wsgiref.simple_server import make_server as wsgiref_server

        class Quiet(WSGIRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

        return wsgiref_server(host, port, app, handler_class=Quiet)


# ---------------------------------------------------------------- entry point


def record(
    config: Config,
    name: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    run: str | None = None,
    force: bool = False,
    console: Console,
) -> Tape | None:
    validate_tape_name(name)
    path = config.tape_path(name)
    if path.exists() and not force:
        raise ConfigError(f"A tape called {name!r} already exists. Use --force to record over it.")
    note = recover_interrupted(config.tmp_dir)
    if note:
        console.print(Text(f"note: {note}", style="yellow"))
    if not _port_free(host, port):
        raise ConfigError(f"Port {port} on {host} is already in use. Pick another with --port.")

    os.chdir(config.root)
    for extra in reversed(config.python_paths()):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    os.environ.update(config.resolved_env())

    db = Database.from_url(config.database, config.root) if config.database else None
    state: dict[str, Any] = {"kind": "none"}
    seed = config.seeds_dir / f"{name}.sql"
    pending_seed = config.tmp_dir / f"seed-{name}.sql"
    if config.reset:
        state = {"kind": "reset", "hook": config.reset}
    elif isinstance(db, SqliteDatabase):
        # Saved aside, and only put in place once the first request is recorded, so an
        # empty recording never disturbs an existing tape.
        existed = db.dump_seed(pending_seed)
        state = {"kind": "sqlite", "seed": f"seeds/{name}.sql", "existed": existed}
    elif db is not None:
        console.print(
            Text(
                "note: without a `reset` hook, replays start from whatever is in the database at the time. "
                "Add one so results are repeatable (see docs/configuration.md).",
                style="yellow",
            )
        )

    app = load_object(config.app, what="app")
    interface = detect_interface(app, config.interface)
    reset = load_object(config.reset, what="reset") if config.reset else None

    tape = Tape(name=name, app=config.app, recorded_at=format_at(now_local()), state=state)
    recorder = Recorder(config, tape, db, console)
    if state["kind"] == "sqlite":
        recorder.pending_seed = (pending_seed, seed)
    if interface == "wsgi":
        if reset is not None:
            console.print(Text(f"Running reset hook {config.reset} before recording.", style="dim"))
            _call_reset_sync(reset, app)
        wrapped = recorder.wsgi(app)
    else:
        if reset is not None:
            console.print(Text(f"Reset hook {config.reset} will run at app startup.", style="dim"))
        wrapped = recorder.asgi(app, reset, app)

    server = _Server(interface, wrapped, host, port)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    console.print(
        Text.assemble(
            "Recording ",
            (name, "bold"),
            f" from {describe_app(app)} ({interface.upper()}) on ",
            (url, "bold cyan"),
        )
    )
    if db is not None:
        console.print(Text(f"Watching database {db.describe()}", style="dim"))

    try:
        if run:
            _record_with_command(server, run, url, console)
        else:
            console.print(
                Text(
                    "Use your app as you normally would. Press Ctrl+C when you're done.\n",
                    style="dim",
                )
            )
            server.serve_forever()
    except KeyboardInterrupt:
        pass

    if not tape.exchanges:
        console.print("\nNothing was recorded, so no tape was saved.")
        with contextlib.suppress(FileNotFoundError):
            pending_seed.unlink()
        return None
    return tape


def _record_with_command(server: _Server, command: str, url: str, console: Console) -> None:
    thread = threading.Thread(target=server.serve_forever, name="unbroken-recorder", daemon=True)
    thread.start()
    if not _wait_for_port(server.host, server.port):
        server.stop()
        raise ConfigError(f"The app didn't start listening on {url}.")
    console.print(Text(f"Running: {command}\n", style="dim"))
    env = os.environ.copy()
    env["UNBROKEN_URL"] = url
    try:
        completed = subprocess.run(command, env=env, shell=True)
        if completed.returncode != 0:
            console.print(
                Text(f"\nThe command exited with code {completed.returncode}.", style="yellow")
            )
    except FileNotFoundError as exc:
        raise ConfigError(f"Could not run {command!r}: {exc}") from None
    finally:
        server.stop()
        thread.join(timeout=15)
