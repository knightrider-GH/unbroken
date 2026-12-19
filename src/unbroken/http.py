"""How requests and responses are stored in a tape, and turned back into bytes.

Headers are stored as a dict with lowercase names; a header that appears
more than once (``set-cookie``) becomes a list. Bodies are stored in the most
readable form that still round-trips:

* ``json``   - parsed JSON (requests only when re-serialising gives the exact bytes back)
* ``text``   - decoded text
* ``base64`` - anything binary
* ``digest`` - responses too large to keep; only the SHA-256 is compared
* ``empty``  - no body
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import zlib
from collections.abc import Iterable
from typing import Any

HeaderDict = dict[str, Any]

# Request headers that only describe the connection or the browser, never the API call.
DROP_REQUEST_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "te",
    "upgrade",
    "content-length",
    "accept-encoding",
    "upgrade-insecure-requests",
    "dnt",
    "priority",
}
DROP_REQUEST_PREFIXES = ("sec-ch-", "sec-fetch-")

# Response headers that are about transport or the clock, not behaviour.
DROP_RESPONSE_HEADERS = {
    "date",
    "server",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "content-length",
}

JSON_FORMATS = {
    "compact": {"separators": (",", ":"), "ensure_ascii": False},
    "compact-ascii": {"separators": (",", ":"), "ensure_ascii": True},
    "spaced": {"ensure_ascii": False},
    "spaced-ascii": {"ensure_ascii": True},
}

_TEXTUAL_TYPES = (
    "text/",
    "application/xml",
    "application/javascript",
    "application/x-www-form-urlencoded",
    "application/graphql",
    "application/x-ndjson",
)


def headers_to_dict(pairs: Iterable[tuple[str, str]], *, request: bool) -> HeaderDict:
    out: HeaderDict = {}
    drop = DROP_REQUEST_HEADERS if request else DROP_RESPONSE_HEADERS
    for name, value in pairs:
        key = name.lower()
        if key in drop or (request and key.startswith(DROP_REQUEST_PREFIXES)):
            continue
        if key in out:
            existing = out[key]
            if isinstance(existing, list):
                existing.append(value)
            else:
                out[key] = [existing, value]
        else:
            out[key] = value
    return dict(sorted(out.items()))


def headers_to_pairs(headers: HeaderDict) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for name, value in headers.items():
        if isinstance(value, list):
            pairs.extend((name, str(v)) for v in value)
        else:
            pairs.append((name, str(value)))
    return pairs


def get_header(headers: HeaderDict, name: str) -> str | None:
    value = headers.get(name.lower())
    if isinstance(value, list):
        return value[0] if value else None
    return value


def is_json_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    mime = content_type.split(";", 1)[0].strip().lower()
    return (
        mime == "application/json" or mime.endswith("+json") or mime == "application/problem+json"
    )


def charset_of(content_type: str | None) -> str:
    if content_type:
        for part in content_type.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                return value.strip().strip('"')
    return "utf-8"


def decode_content(raw: bytes, content_encoding: str | None) -> bytes:
    """Undo gzip/deflate so stored bodies are readable. Unknown encodings are left alone."""
    enc = (content_encoding or "").strip().lower()
    try:
        if enc in ("gzip", "x-gzip"):
            return gzip.decompress(raw)
        if enc == "deflate":
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, zlib.error, EOFError):
        pass
    return raw


def encode_body(
    raw: bytes, content_type: str | None, *, exact: bool, max_body: int | None = None
) -> dict[str, Any]:
    """Turn body bytes into a stored representation.

    ``exact=True`` is used for requests: the stored form must reproduce the
    original bytes, because that's what gets sent again on replay.
    """
    if not raw:
        return {"encoding": "empty"}
    if max_body is not None and not exact and len(raw) > max_body:
        return {
            "encoding": "digest",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
        }

    charset = charset_of(content_type)
    text: str | None
    try:
        text = raw.decode(charset)
    except (UnicodeDecodeError, LookupError):
        text = None

    if text is not None and (is_json_type(content_type) or _looks_like_json(text)):
        try:
            value = json.loads(text)
        except ValueError:
            value = _NOT_JSON
        if value is not _NOT_JSON:
            if not exact:
                return {"encoding": "json", "body": value}
            for fmt, kwargs in JSON_FORMATS.items():
                try:
                    if json.dumps(value, allow_nan=False, **kwargs).encode("utf-8") == raw:  # type: ignore[arg-type]
                        return {"encoding": "json", "json_format": fmt, "body": value}
                except (ValueError, UnicodeEncodeError):
                    break

    if text is not None and (_is_textual(content_type) or "\x00" not in text):
        if text.encode(charset) == raw:
            stored: dict[str, Any] = {"encoding": "text", "body": text}
            if charset.lower() not in ("utf-8", "utf8"):
                stored["charset"] = charset
            return stored

    return {"encoding": "base64", "body": base64.b64encode(raw).decode("ascii")}


def decode_body(stored: dict[str, Any]) -> bytes:
    encoding = stored.get("encoding", "empty")
    if encoding == "empty":
        return b""
    if encoding == "json":
        kwargs = JSON_FORMATS.get(stored.get("json_format", "compact"), JSON_FORMATS["compact"])
        return json.dumps(stored["body"], **kwargs).encode("utf-8")  # type: ignore[arg-type]
    if encoding == "text":
        return stored["body"].encode(stored.get("charset", "utf-8"))
    if encoding == "base64":
        return base64.b64decode(stored["body"])
    raise ValueError(f"cannot rebuild a {encoding!r} body")


def body_for_compare(stored: dict[str, Any]) -> Any:
    """The value the differ looks at for a stored body."""
    encoding = stored.get("encoding", "empty")
    if encoding == "empty":
        return None
    if encoding in ("json", "text"):
        return stored.get("body")
    if encoding == "base64":
        raw = base64.b64decode(stored["body"])
        return BinaryRef(hashlib.sha256(raw).hexdigest(), len(raw))
    if encoding == "digest":
        return BinaryRef(stored["sha256"], stored.get("size", 0))
    return stored.get("body")


class BinaryRef:
    """Stand-in for binary bodies: equal when the bytes are equal."""

    __slots__ = ("sha256", "size")

    def __init__(self, sha256: str, size: int) -> None:
        self.sha256 = sha256
        self.size = size

    def __eq__(self, other: object) -> bool:
        return isinstance(other, BinaryRef) and other.sha256 == self.sha256

    def __hash__(self) -> int:
        return hash(self.sha256)

    def __repr__(self) -> str:
        return f"<binary {self.size} bytes, sha256 {self.sha256[:12]}>"


def split_host(host: str | None, scheme: str) -> tuple[str, int]:
    default = 443 if scheme == "https" else 80
    if not host:
        return "localhost", default
    if host.startswith("["):  # IPv6 literal
        end = host.find("]")
        name = host[1:end]
        rest = host[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else default
        return name, port
    name, _, port_s = host.partition(":")
    return name, int(port_s) if port_s.isdigit() else default


class _NotJson:
    pass


_NOT_JSON = _NotJson()


def _looks_like_json(text: str) -> bool:
    s = text.lstrip()
    return s[:1] in ("{", "[")


def _is_textual(content_type: str | None) -> bool:
    if not content_type:
        return False
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime.startswith(_TEXTUAL_TYPES) or mime.endswith(("+xml", "+json"))
