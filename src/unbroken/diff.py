"""Comparing what a request did before with what it does now.

Each exchange is turned into a small tree::

    {"status": 201, "headers": {...}, "body": <json/text/binary>, "db": {...}}

and the two trees are walked side by side. Paths look like
``body.items[2].price`` or ``db.orders.added[0].total`` so they can be shown
to people, written into ``ignore`` settings, and stored as learned noise.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .http import BinaryRef, body_for_compare
from .timeequiv import numbers_equivalent, parse_at, strings_equivalent

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_INDEX = re.compile(r"\[\d+\]")


@dataclass
class Change:
    path: str
    kind: str  # changed | added | removed | reordered | text
    before: Any = None
    after: Any = None
    lines: list[str] = field(default_factory=list)
    # For text bodies: the (expected_line, actual_line) pairs that differ, used to learn noise.
    pairs: list[tuple[str, str]] = field(default_factory=list, repr=False)
    unpaired: bool = False

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"path": self.path, "kind": self.kind}
        if self.kind in ("changed", "removed", "reordered"):
            data["before"] = _jsonable(self.before)
        if self.kind in ("changed", "added", "reordered"):
            data["after"] = _jsonable(self.after)
        if self.lines:
            data["diff"] = self.lines
        return data


def join_path(base: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{base}[{key}]"
    if _IDENT.match(key):
        return f"{base}.{key}" if base else key
    return f"{base}[{json.dumps(key)}]"


def generalize(path: str) -> str:
    """``body.items[3].id`` -> ``body.items[*].id``."""
    return _INDEX.sub("[*]", path)


class Volatile:
    """Paths (and text-line patterns) whose values are allowed to change between runs."""

    def __init__(self, patterns: Iterable[str] = ()) -> None:
        self.patterns: list[str] = []
        self._paths: list[re.Pattern[str]] = []
        self._lines: list[re.Pattern[str]] = []
        for pattern in patterns:
            self.add(pattern)

    def add(self, pattern: str) -> None:
        if pattern in self.patterns:
            return
        if pattern.startswith("line:"):
            try:
                self._lines.append(re.compile(pattern[5:]))
            except re.error:
                return
        else:
            self._paths.append(_path_regex(pattern))
        self.patterns.append(pattern)

    def covers(self, path: str) -> bool:
        return any(rx.match(path) for rx in self._paths)

    def line_ok(self, a: str, b: str) -> bool:
        return any(rx.fullmatch(a) and rx.fullmatch(b) for rx in self._lines)


def _path_regex(pattern: str) -> re.Pattern[str]:
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("[*]", i):
            out.append(r"\[\d+\]")
            i += 3
        elif pattern.startswith(".*", i) and (i + 2 == len(pattern) or pattern[i + 2] in ".["):
            out.append(r"(?:\.[^.\[]+|\[\"[^\"]*\"\])")
            i += 2
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    # A pattern covers the path itself and everything underneath it.
    return re.compile("^" + "".join(out) + r"(?=$|[.\[])")


def exchange_tree(exchange: dict[str, Any]) -> dict[str, Any]:
    response = exchange.get("response", {})
    tree: dict[str, Any] = {
        "status": response.get("status"),
        "headers": response.get("headers", {}),
        "body": body_for_compare(response),
    }
    if exchange.get("db") is not None:
        tree["db"] = exchange["db"]
    return tree


class Comparer:
    def __init__(
        self,
        volatile: Volatile | None = None,
        at_expected: datetime | None = None,
        at_actual: datetime | None = None,
    ) -> None:
        self.volatile = volatile or Volatile()
        self.at_a = at_expected
        self.at_b = at_actual

    def compare_exchanges(self, expected: dict[str, Any], actual: dict[str, Any]) -> list[Change]:
        self.at_a = parse_at(expected.get("at"))
        self.at_b = parse_at(actual.get("at"))
        a, b = exchange_tree(expected), exchange_tree(actual)
        out: list[Change] = []
        if a["status"] != b["status"]:
            out.append(Change("status", "changed", a["status"], b["status"]))
        self._dict(a["headers"], b["headers"], "headers", out)
        text_body = (
            expected.get("response", {}).get("encoding") == "text"
            and actual.get("response", {}).get("encoding") == "text"
        )
        if text_body:
            self._text(a["body"], b["body"], "body", out)
        else:
            self._value(a["body"], b["body"], "body", out)
        if "db" in a or "db" in b:
            self._dict(a.get("db") or {}, b.get("db") or {}, "db", out)
        return out

    def _value(self, a: Any, b: Any, path: str, out: list[Change]) -> None:
        if self.volatile.covers(path):
            return
        if isinstance(a, dict) and isinstance(b, dict):
            self._dict(a, b, path, out)
        elif isinstance(a, list) and isinstance(b, list):
            self._list(a, b, path, out)
        elif not self._leaf_equal(a, b):
            out.append(Change(path, "changed", a, b))

    def _dict(self, a: dict[str, Any], b: dict[str, Any], path: str, out: list[Change]) -> None:
        if self.volatile.covers(path):
            return
        for key, value in a.items():
            sub = join_path(path, key)
            if key not in b:
                out.append(Change(sub, "removed", before=value))
            else:
                self._value(value, b[key], sub, out)
        for key, value in b.items():
            if key not in a:
                out.append(Change(join_path(path, key), "added", after=value))

    def _list(self, a: list[Any], b: list[Any], path: str, out: list[Change]) -> None:
        key = _identity_key(a, b)
        if key is not None:
            ids_a = [item[key] for item in a]
            ids_b = [item[key] for item in b]
            common = [i for i in ids_a if i in set(ids_b)]
            common_b = [i for i in ids_b if i in set(ids_a)]
            if common != common_b:
                # Same records, new order: say so once, then compare each record with its twin.
                out.append(Change(path, "reordered", ids_a, ids_b))
                where_b = {v: n for n, v in enumerate(ids_b)}
                for n, item in enumerate(a):
                    sub = join_path(path, n)
                    if item[key] in where_b:
                        self._value(item, b[where_b[item[key]]], sub, out)
                    else:
                        out.append(Change(sub, "removed", before=item))
                seen = set(ids_a)
                for n, item in enumerate(b):
                    if item[key] not in seen:
                        out.append(Change(join_path(path, n), "added", after=item))
                return
        found: list[Change] = []
        for i, (x, y) in enumerate(zip(a, b)):
            self._value(x, y, join_path(path, i), found)
        for i in range(len(b), len(a)):
            found.append(Change(join_path(path, i), "removed", before=a[i]))
        for i in range(len(a), len(b)):
            found.append(Change(join_path(path, i), "added", after=b[i]))
        if (
            found
            and len(a) == len(b)
            and len(a) > 1
            and _canonical_sorted(a) == _canonical_sorted(b)
        ):
            out.append(Change(path, "reordered", a, b))
        else:
            out.extend(found)

    def _leaf_equal(self, a: Any, b: Any) -> bool:
        if type(a) is not type(b):
            return False
        if isinstance(a, str):
            return strings_equivalent(a, self.at_a, b, self.at_b)
        if isinstance(a, (int, float)) and not isinstance(a, bool):
            return numbers_equivalent(a, self.at_a, b, self.at_b)
        if isinstance(a, BinaryRef):
            return a == b
        return bool(a == b)

    def _text(self, a: Any, b: Any, path: str, out: list[Change]) -> None:
        if self.volatile.covers(path) or a == b:
            return
        if not isinstance(a, str) or not isinstance(b, str):
            self._value(a, b, path, out)
            return
        lines_a, lines_b = a.splitlines(), b.splitlines()
        matcher = difflib.SequenceMatcher(None, lines_a, lines_b, autojunk=False)
        rendered: list[str] = []
        pairs: list[tuple[str, str]] = []
        unpaired = False
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            old, new = lines_a[i1:i2], lines_b[j1:j2]
            if tag == "replace" and len(old) == len(new):
                keep_old, keep_new = [], []
                for x, y in zip(old, new):
                    if strings_equivalent(x, self.at_a, y, self.at_b) or self.volatile.line_ok(
                        x, y
                    ):
                        continue
                    keep_old.append(x)
                    keep_new.append(y)
                    pairs.append((x, y))
                old, new = keep_old, keep_new
                if not old:
                    continue
            else:
                unpaired = True
            rendered.append(f"@@ line {i1 + 1} @@")
            rendered.extend(f"- {line}" for line in old)
            rendered.extend(f"+ {line}" for line in new)
        if rendered:
            out.append(Change(path, "text", a, b, lines=rendered, pairs=pairs, unpaired=unpaired))


def compare(
    expected: dict[str, Any], actual: dict[str, Any], volatile: Volatile | None = None
) -> list[Change]:
    return Comparer(volatile).compare_exchanges(expected, actual)


# ---------------------------------------------------------------- noise learning

_TOKEN_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-+/=.%:~")


def noise_patterns(changes: Iterable[Change]) -> list[str]:
    """Turn differences between two runs of the *same* code into volatile patterns."""
    patterns: list[str] = []
    for change in changes:
        if change.kind == "text":
            if change.unpaired:
                patterns.append(generalize(change.path))
                continue
            for a, b in change.pairs:
                pattern = line_pattern(a, b)
                patterns.append(f"line:{pattern}" if pattern else generalize(change.path))
        else:
            patterns.append(generalize(change.path))
    seen: set[str] = set()
    return [p for p in patterns if not (p in seen or seen.add(p))]  # type: ignore[func-returns-value]


def _variable_mask(a: str, b: str) -> list[bool]:
    """Which characters of ``a`` belong to tokens that differ in ``b``."""
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    variable = [True] * len(a)
    for block in matcher.get_matching_blocks():
        if block.size >= 3:
            for k in range(block.a, block.a + block.size):
                variable[k] = False
    for i in range(len(a)):
        if variable[i]:
            j = i - 1
            while j >= 0 and a[j] in _TOKEN_CHARS and not variable[j]:
                variable[j] = True
                j -= 1
    for i in range(len(a) - 1, -1, -1):
        if variable[i]:
            j = i + 1
            while j < len(a) and a[j] in _TOKEN_CHARS and not variable[j]:
                variable[j] = True
                j += 1
    return variable


def differing_tokens(a: str, b: str) -> list[tuple[str, str]]:
    """Pairs of whole tokens that changed between two otherwise similar strings.

    ``'value="abc123"'`` vs ``'value="xyz789"'`` gives ``[("abc123", "xyz789")]``.
    """
    if a == b or not a or not b:
        return []
    mask = _variable_mask(a, b)
    pattern = []
    runs: list[str] = []
    i = 0
    while i < len(a):
        if mask[i]:
            j = i
            while j < len(a) and mask[j]:
                j += 1
            runs.append(a[i:j])
            pattern.append("(.+?)")
            i = j
        else:
            pattern.append(re.escape(a[i]))
            i += 1
    if not runs:
        return []
    try:
        match = re.fullmatch("".join(pattern), b, re.S)
    except re.error:
        return []
    if match is None:
        return []
    return [_trim_shared(old, new) for old, new in zip(runs, match.groups()) if old != new]


def _trim_shared(old: str, new: str) -> tuple[str, str]:
    """Drop shared context such as ``token=`` or ``">`` around a changed token."""
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    cut = max((i + 1 for i in range(prefix) if not old[i].isalnum()), default=0)
    old, new = old[cut:], new[cut:]
    suffix = 0
    while suffix < min(len(old), len(new)) and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    keep = 0
    for i in range(suffix):
        if not old[len(old) - suffix + i].isalnum():
            keep = suffix - i
            break
    if keep:
        old, new = old[: len(old) - keep], new[: len(new) - keep]
    return old, new


def line_pattern(a: str, b: str) -> str | None:
    """A regex matching both lines, with the varying tokens replaced by wildcards."""
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    stable = [False] * len(a)
    for block in matcher.get_matching_blocks():
        if block.size >= 3:
            for k in range(block.a, block.a + block.size):
                stable[k] = True
    # Widen each unstable run to the whole token it sits in.
    variable = [not s for s in stable]
    for i in range(len(a)):
        if variable[i]:
            j = i - 1
            while j >= 0 and a[j] in _TOKEN_CHARS and not variable[j]:
                variable[j] = True
                j -= 1
    for i in range(len(a) - 1, -1, -1):
        if variable[i]:
            j = i + 1
            while j < len(a) and a[j] in _TOKEN_CHARS and not variable[j]:
                variable[j] = True
                j += 1
    parts: list[str] = []
    prev_var = False
    for ch, is_var in zip(a, variable):
        if is_var:
            if not prev_var:
                parts.append(".*?")
        else:
            parts.append(re.escape(ch))
        prev_var = is_var
    if not a or not b:
        return None
    pattern = "".join(parts)
    if not pattern.replace(".*?", "").strip():
        # Nothing stable left: allow only a same-length token on that line.
        core_a, core_b = a.strip(), b.strip()
        if (
            len(core_a) == len(core_b) >= 8
            and set(core_a) <= _TOKEN_CHARS
            and set(core_b) <= _TOKEN_CHARS
        ):
            lead = a[: len(a) - len(a.lstrip())]
            trail = a[len(a.rstrip()) :]
            pattern = (
                re.escape(lead)
                + "["
                + re.escape("".join(sorted(_TOKEN_CHARS)))
                + "]"
                + "{"
                + str(len(core_a))
                + "}"
                + re.escape(trail)
            )
        else:
            return None
    try:
        rx = re.compile(pattern)
    except re.error:
        return None
    if rx.fullmatch(a) and rx.fullmatch(b):
        return pattern
    return None


# ---------------------------------------------------------------- helpers


_ID_KEYS = ("id", "uuid", "pk", "key", "slug", "code")


def _identity_key(a: list[Any], b: list[Any]) -> str | None:
    """A field that identifies records in both lists (``id`` and friends), if there is one."""
    if len(a) < 2 or not b:
        return None
    if not all(isinstance(x, dict) for x in a) or not all(isinstance(y, dict) for y in b):
        return None
    for key in _ID_KEYS:
        try:
            ids_a = [x[key] for x in a]
            ids_b = [y[key] for y in b]
        except KeyError:
            continue
        if not all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in ids_a + ids_b):
            continue
        if len(set(ids_a)) == len(ids_a) and len(set(ids_b)) == len(ids_b):
            return key
    return None


def _canonical_sorted(items: list[Any]) -> list[str]:
    return sorted(json.dumps(_jsonable(x), sort_keys=True, default=str) for x in items)


def _jsonable(value: Any) -> Any:
    if isinstance(value, BinaryRef):
        return repr(value)
    return value


def short(value: Any, limit: int = 60) -> str:
    """Compact one-line rendering for reports."""
    if isinstance(value, BinaryRef):
        text = repr(value)
    elif isinstance(value, str):
        text = json.dumps(value, ensure_ascii=False)
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=False, default=str)
        except (TypeError, ValueError):
            text = repr(value)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__
