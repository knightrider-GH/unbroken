"""Building exchange dicts (request + response + db effects) from raw HTTP pieces."""

from __future__ import annotations

from typing import Any

from .http import decode_content, encode_body, get_header, headers_to_dict
from .timeequiv import format_at, now_local


def build_request(
    method: str,
    scheme: str,
    raw_path: str,
    query: str,
    header_pairs: list[tuple[str, str]],
    body: bytes,
) -> dict[str, Any]:
    headers = headers_to_dict(header_pairs, request=True)
    request: dict[str, Any] = {
        "method": method.upper(),
        "path": raw_path or "/",
    }
    if query:
        request["query"] = query
    if scheme != "http":
        request["scheme"] = scheme
    request["headers"] = headers
    request.update(encode_body(body, get_header(headers, "content-type"), exact=True))
    return request


def build_response(
    status: int, header_pairs: list[tuple[str, str]], body: bytes, max_body: int
) -> dict[str, Any]:
    headers = headers_to_dict(header_pairs, request=False)
    raw = decode_content(body, get_header(headers, "content-encoding"))
    response: dict[str, Any] = {"status": status, "headers": headers}
    response.update(
        encode_body(raw, get_header(headers, "content-type"), exact=False, max_body=max_body)
    )
    return response


def make_exchange(
    request: dict[str, Any],
    response: dict[str, Any],
    db: dict[str, Any] | None,
    at: str | None = None,
    app_error: str | None = None,
) -> dict[str, Any]:
    exchange: dict[str, Any] = {
        "at": at or format_at(now_local()),
        "request": request,
        "response": response,
    }
    if db:  # only requests that changed something carry a "db" entry
        exchange["db"] = db
    if app_error:
        exchange["app_error"] = app_error
    return exchange


def describe_request(request: dict[str, Any]) -> str:
    path = request.get("path", "/")
    if request.get("query"):
        path += "?" + request["query"]
    return f"{request.get('method', 'GET')} {path}"
