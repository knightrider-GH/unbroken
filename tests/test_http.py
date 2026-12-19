import gzip
import json

import pytest

from unbroken.http import (
    BinaryRef,
    body_for_compare,
    decode_body,
    decode_content,
    encode_body,
    headers_to_dict,
    headers_to_pairs,
    split_host,
)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":1,"b":[1,2]}',
        b'{"a": 1, "b": [1, 2]}',
        json.dumps({"name": "Véd"}).encode(),
        json.dumps({"name": "Véd"}, ensure_ascii=False, separators=(",", ":")).encode(),
    ],
)
def test_request_json_round_trips_exactly(raw):
    stored = encode_body(raw, "application/json", exact=True)
    assert stored["encoding"] == "json"
    assert decode_body(stored) == raw


def test_request_json_with_odd_formatting_is_kept_as_text():
    raw = b'{\n  "a": 1e5\n}'
    stored = encode_body(raw, "application/json", exact=True)
    assert stored["encoding"] == "text"
    assert decode_body(stored) == raw


def test_response_json_is_parsed():
    stored = encode_body(b'{\n "ok": true\n}', "application/json", exact=False)
    assert stored == {"encoding": "json", "body": {"ok": True}}


def test_text_binary_and_empty():
    assert encode_body(b"", None, exact=True) == {"encoding": "empty"}
    assert encode_body(b"hello", "text/plain", exact=True) == {"encoding": "text", "body": "hello"}
    png = b"\x89PNG\r\n\x1a\n\x00\x00"
    stored = encode_body(png, "image/png", exact=True)
    assert stored["encoding"] == "base64"
    assert decode_body(stored) == png
    assert isinstance(body_for_compare(stored), BinaryRef)


def test_latin1_text_keeps_its_charset():
    raw = "café".encode("latin-1")
    stored = encode_body(raw, "text/plain; charset=latin-1", exact=True)
    assert stored["charset"] == "latin-1"
    assert decode_body(stored) == raw


def test_large_responses_are_digested():
    stored = encode_body(b"x" * 100, "text/plain", exact=False, max_body=10)
    assert stored["encoding"] == "digest"
    assert body_for_compare(stored) == body_for_compare(
        encode_body(b"x" * 100, "text/plain", exact=False, max_body=10)
    )


def test_headers_drop_transport_noise_and_keep_repeats():
    pairs = [("Content-Type", "a"), ("Set-Cookie", "x=1"), ("Set-Cookie", "y=2"), ("Date", "now")]
    headers = headers_to_dict(pairs, request=False)
    assert headers == {"content-type": "a", "set-cookie": ["x=1", "y=2"]}
    assert headers_to_pairs(headers) == [
        ("content-type", "a"),
        ("set-cookie", "x=1"),
        ("set-cookie", "y=2"),
    ]
    req = headers_to_dict(
        [("Accept-Encoding", "gzip"), ("Sec-Fetch-Mode", "cors"), ("X-Thing", "1")], request=True
    )
    assert req == {"x-thing": "1"}


def test_gzip_is_undone():
    assert decode_content(gzip.compress(b"hi"), "gzip") == b"hi"
    assert decode_content(b"not gzip", "gzip") == b"not gzip"


def test_split_host():
    assert split_host("example.com:8080", "http") == ("example.com", 8080)
    assert split_host("example.com", "https") == ("example.com", 443)
    assert split_host("[::1]:9000", "http") == ("::1", 9000)
    assert split_host(None, "http") == ("localhost", 80)
