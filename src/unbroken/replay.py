"""Sending recorded requests to the app again, in-process.

No server and no network: WSGI apps are called directly, ASGI apps are
driven through their lifespan and http scopes inside one event loop. That
keeps replays fast and deterministic, and lets us read the database between
requests without racing anything.
"""

from __future__ import annotations

import asyncio
import difflib
import io
import re
import sys
import traceback
from collections.abc import Callable
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import quote, quote_plus, unquote, unquote_to_bytes

from .diff import differing_tokens, exchange_tree
from .http import decode_body, headers_to_pairs, split_host

RawResponse = tuple[int, list[tuple[str, str]], bytes, str | None]


class ReplayError(Exception):
    pass


# ---------------------------------------------------------------- WSGI


def call_wsgi(
    app: Callable[..., Any],
    method: str,
    scheme: str,
    raw_path: str,
    query: str,
    header_pairs: list[tuple[str, str]],
    body: bytes,
) -> RawResponse:
    host_header = next((v for k, v in header_pairs if k.lower() == "host"), None)
    server_name, server_port = split_host(host_header, scheme)
    errors = io.StringIO()
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "SCRIPT_NAME": "",
        "PATH_INFO": unquote_to_bytes(raw_path).decode("latin-1"),
        "QUERY_STRING": query,
        "REQUEST_URI": raw_path + (f"?{query}" if query else ""),
        "RAW_URI": raw_path + (f"?{query}" if query else ""),
        "SERVER_NAME": server_name,
        "SERVER_PORT": str(server_port),
        "SERVER_PROTOCOL": "HTTP/1.1",
        "REMOTE_ADDR": "127.0.0.1",
        "REMOTE_PORT": "50000",
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": scheme,
        "wsgi.input": io.BytesIO(body),
        "wsgi.errors": errors,
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        "CONTENT_LENGTH": str(len(body)) if body else "",
    }
    for name, value in header_pairs:
        key = name.upper().replace("-", "_")
        if key == "CONTENT_TYPE":
            environ["CONTENT_TYPE"] = value
            continue
        if key == "CONTENT_LENGTH":
            continue
        environ_key = f"HTTP_{key}"
        if environ_key in environ:
            sep = "; " if key == "COOKIE" else ", "
            environ[environ_key] = f"{environ[environ_key]}{sep}{value}"
        else:
            environ[environ_key] = value
    if not body:
        environ.pop("CONTENT_LENGTH")

    captured: dict[str, Any] = {}
    chunks: list[bytes] = []

    def start_response(
        status: str, headers: list[tuple[str, str]], exc_info: Any = None
    ) -> Callable[[bytes], None]:
        if exc_info and captured.get("sent"):
            raise exc_info[1].with_traceback(exc_info[2])
        captured["status"] = status
        captured["headers"] = list(headers)
        return chunks.append

    result = app(environ, start_response)
    try:
        for chunk in result:
            if chunk:
                captured["sent"] = True
                chunks.append(chunk)
    finally:
        close = getattr(result, "close", None)
        if close is not None:
            close()
    if "status" not in captured:
        raise ReplayError("the app returned without calling start_response")
    status = int(str(captured["status"]).split(" ", 1)[0])
    log = errors.getvalue().strip() or None
    return status, captured["headers"], b"".join(chunks), log


# ---------------------------------------------------------------- ASGI


class AsgiClient:
    def __init__(self, app: Callable[..., Any]) -> None:
        self.app = app
        self.state: dict[str, Any] = {}
        self.lifespan_supported = False
        self._task: asyncio.Task[None] | None = None
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def startup(self) -> None:
        scope = {
            "type": "lifespan",
            "asgi": {"version": "3.0", "spec_version": "2.0"},
            "state": self.state,
        }

        async def receive() -> dict[str, Any]:
            return await self._to_app.get()

        async def send(message: dict[str, Any]) -> None:
            await self._from_app.put(message)

        async def run() -> None:
            try:
                await self.app(scope, receive, send)
            except BaseException as exc:
                await self._from_app.put({"type": "unbroken.lifespan.error", "exc": exc})
            else:
                await self._from_app.put({"type": "unbroken.lifespan.returned"})

        self._task = asyncio.ensure_future(run())
        await self._to_app.put({"type": "lifespan.startup"})
        message = await self._from_app.get()
        kind = message["type"]
        if kind == "lifespan.startup.complete":
            self.lifespan_supported = True
        elif kind == "lifespan.startup.failed":
            raise ReplayError(f"the app's startup failed: {message.get('message') or 'no message'}")
        else:
            # The app doesn't speak lifespan (allowed by the spec): carry on without it.
            self.lifespan_supported = False
            exc = message.get("exc")
            if exc is not None:
                print(
                    "unbroken: the app's lifespan handler raised; continuing without it:",
                    file=sys.stderr,
                )
                traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)

    async def shutdown(self) -> None:
        if self.lifespan_supported and self._task and not self._task.done():
            await self._to_app.put({"type": "lifespan.shutdown"})
            try:
                await asyncio.wait_for(self._from_app.get(), timeout=10)
            except asyncio.TimeoutError:
                pass
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass

    async def request(
        self,
        method: str,
        scheme: str,
        raw_path: str,
        query: str,
        header_pairs: list[tuple[str, str]],
        body: bytes,
    ) -> RawResponse:
        host_header = next((v for k, v in header_pairs if k.lower() == "host"), None)
        server = split_host(host_header, scheme)
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": unquote(raw_path),
            "raw_path": raw_path.encode("latin-1", "replace"),
            "query_string": query.encode("latin-1", "replace"),
            "root_path": "",
            "headers": [(k.lower().encode("latin-1"), _encode_header(v)) for k, v in header_pairs],
            "client": ("127.0.0.1", 50000),
            "server": server,
            "state": dict(self.state),
        }
        if body:
            scope["headers"].append((b"content-length", str(len(body)).encode()))
        done = asyncio.Event()
        delivered = False
        status: int | None = None
        headers: list[tuple[str, str]] = []
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            kind = message["type"]
            if kind == "http.response.start":
                status = int(message["status"])
                headers.extend(
                    (bytes(k).decode("latin-1"), bytes(v).decode("latin-1"))
                    for k, v in message.get("headers", [])
                )
            elif kind == "http.response.body":
                chunks.append(bytes(message.get("body", b"")))
                if not message.get("more_body", False):
                    done.set()

        error: str | None = None
        try:
            await self.app(scope, receive, send)
        except Exception:
            # Starlette sends its 500 page and then re-raises; keep the traceback for the report.
            error = traceback.format_exc()
            if status is None:
                raise
        finally:
            done.set()
        if status is None:
            raise ReplayError("the app returned without sending a response")
        return status, headers, b"".join(chunks), error


def _encode_header(value: str) -> bytes:
    try:
        return value.encode("latin-1")
    except UnicodeEncodeError:
        return value.encode("utf-8")


# ---------------------------------------------------------------- correlation

_TOKENISH = re.compile(r"^[A-Za-z0-9_\-+/=.:%~]{6,}$")


def _is_id_key(key: str) -> bool:
    return key.lower() in ("id", "pk", "uuid") or key.endswith(("_id", "Id", "_ID"))


def _is_tokenish(value: str) -> bool:
    if not _TOKENISH.match(value):
        return False
    if any(c.isdigit() for c in value):
        return True
    # Long random strings without digits still mix upper and lower case.
    return len(value) >= 20 and any(c.isupper() for c in value) and any(c.islower() for c in value)


class Correlator:
    """Carries values the server handed out (tokens, ids, cookies) into later requests.

    If the login response contained token ``abc123`` when recorded and ``xyz789``
    now, every later request that sent ``abc123`` will send ``xyz789`` instead.
    """

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.ints: dict[str, str] = {}

    def learn(self, recorded: dict[str, Any], actual: dict[str, Any]) -> None:
        old, new = exchange_tree(recorded), exchange_tree(actual)
        old_body, new_body = old.get("body"), new.get("body")
        if isinstance(old_body, str) and isinstance(new_body, str):
            self._learn_text(old_body, new_body)
        else:
            self._walk(old_body, new_body)
        self._walk(_correlatable_headers(old["headers"]), _correlatable_headers(new["headers"]))
        old_cookies = _cookies(recorded.get("response", {}).get("headers", {}))
        new_cookies = _cookies(actual.get("response", {}).get("headers", {}))
        for name, value in old_cookies.items():
            fresh = new_cookies.get(name)
            if fresh is not None and fresh != value and len(value) >= 4:
                self.strings[value] = fresh

    def _learn_text(self, a: str, b: str) -> None:
        """Tokens embedded in HTML or text (CSRF fields, reset links) that changed."""
        lines_a, lines_b = a.splitlines(), b.splitlines()
        matcher = difflib.SequenceMatcher(None, lines_a, lines_b, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "replace" and i2 - i1 == j2 - j1:
                for x, y in zip(lines_a[i1:i2], lines_b[j1:j2]):
                    self._learn_tokens(x, y)

    def _learn_tokens(self, a: str, b: str) -> None:
        for old, new in differing_tokens(a, b):
            if _is_tokenish(old) and len(old) >= 8:
                self._remember(self.strings, old, new)
                quoted_old, quoted_new = quote_plus(old), quote_plus(new)
                if quoted_old != old:
                    self._remember(self.strings, quoted_old, quoted_new)

    def _walk(self, a: Any, b: Any, key: str = "") -> None:
        # Values inside lists are never learned: if the list is merely reordered, pairing
        # items by position would map one record's id onto another's.
        if isinstance(a, dict) and isinstance(b, dict):
            for k in a.keys() & b.keys():
                self._walk(a[k], b[k], str(k))
        elif isinstance(a, str) and isinstance(b, str) and a != b:
            if _is_tokenish(a):
                self._remember(self.strings, a, b)
            else:
                self._learn_tokens(a, b)
        elif (
            isinstance(a, int)
            and isinstance(b, int)
            and not isinstance(a, bool)
            and not isinstance(b, bool)
            and a != b
            and _is_id_key(key)
        ):
            self._remember(self.ints, str(a), str(b))

    @staticmethod
    def _remember(table: dict[str, str], old: str, new: str) -> None:
        # One recorded value can only stand for one new value; if two responses
        # disagree, it isn't a server-issued token and is better left alone.
        if table.get(old, new) != new:
            table[old] = old
        else:
            table[old] = new

    def _sub(self, text: str, *, min_len: int = 8) -> str:
        keys = [k for k in self.strings if len(k) >= min_len and k in text]
        if not keys:
            return text
        rx = re.compile("|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True)))
        return rx.sub(lambda m: self.strings[m.group(0)], text)

    def _segment(self, segment: str) -> str:
        decoded = unquote(segment)
        mapped = self.strings.get(decoded) or self.ints.get(decoded)
        if mapped is None:
            return segment
        return quote(mapped, safe="-._~!$&'()*+,;=:@")

    def apply(self, request: dict[str, Any]) -> dict[str, Any]:
        if not self.strings and not self.ints:
            return request
        req = dict(request)
        path = req.get("path", "/")
        path = "/".join(self._segment(s) for s in path.split("/"))
        req["path"] = self._sub(path)
        if req.get("query"):
            parts = []
            for piece in req["query"].split("&"):
                key, eq, value = piece.partition("=")
                if eq:
                    value = self._segment(value)
                parts.append(f"{key}{eq}{value}")
            req["query"] = self._sub("&".join(parts))
        headers: dict[str, Any] = {}
        for name, value in req.get("headers", {}).items():
            if name == "cookie":
                headers[name] = _map_list(value, self._cookie_header)
            else:
                headers[name] = _map_list(value, lambda v: self.strings.get(v, self._sub(v)))
        req["headers"] = headers
        encoding = req.get("encoding")
        if encoding == "text":
            req["body"] = self._sub(req["body"])
        elif encoding == "json":
            req["body"] = self._json(req["body"])
        return req

    def _json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.strings.get(value, self._sub(value))
        if isinstance(value, list):
            return [self._json(v) for v in value]
        if isinstance(value, dict):
            return {k: self._json(v) for k, v in value.items()}
        return value

    def _cookie_header(self, value: str) -> str:
        out = []
        for part in value.split(";"):
            name, eq, val = part.strip().partition("=")
            if eq and val in self.strings:
                val = self.strings[val]
            out.append(f"{name}{eq}{val}" if eq else name)
        return "; ".join(p for p in out if p)


def _map_list(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, list):
        return [fn(v) for v in value]
    return fn(value)


_HEADER_HINTS = ("token", "session", "csrf", "xsrf", "-id", "key")


def _correlatable_headers(headers: dict[str, Any]) -> dict[str, Any]:
    """Response headers that can carry server-issued values a client sends back later."""
    keep = {}
    for name, value in headers.items():
        if name in ("location", "content-location", "etag") or any(
            h in name for h in _HEADER_HINTS
        ):
            keep[name] = value
    return keep


def _cookies(headers: dict[str, Any]) -> dict[str, str]:
    raw = headers.get("set-cookie")
    if raw is None:
        return {}
    values = raw if isinstance(raw, list) else [raw]
    jar: dict[str, str] = {}
    for header in values:
        cookie: SimpleCookie = SimpleCookie()
        try:
            cookie.load(header)
        except Exception:
            continue
        for name, morsel in cookie.items():
            jar[name] = morsel.value
    return jar


def request_parts(
    request: dict[str, Any],
) -> tuple[str, str, str, str, list[tuple[str, str]], bytes]:
    body = decode_body(request)
    return (
        request.get("method", "GET"),
        request.get("scheme", "http"),
        request.get("path", "/"),
        request.get("query", ""),
        headers_to_pairs(request.get("headers", {})),
        body,
    )


def unhandled(exc: BaseException) -> RawResponse:
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return (
        500,
        [("content-type", "text/plain; charset=utf-8")],
        b"Unhandled exception (raised by the app)",
        text,
    )


__all__ = [
    "AsgiClient",
    "Correlator",
    "ReplayError",
    "call_wsgi",
    "request_parts",
    "unhandled",
]
