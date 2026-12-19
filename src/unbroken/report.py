"""Turning a check report into something for people, CI, and coding agents."""

from __future__ import annotations

import io
import json
import os
import re
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.text import Text

from .core import ExchangeResult, Report, TapeResult
from .diff import Change, short, type_name

MAX_TEXT_LINES = 30


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


# ---------------------------------------------------------------- shared wording


_DB_OP = re.compile(
    r'^db\.(?P<table>[^.\[]+|\["(?:[^"\\]|\\.)*"\])\.(?P<op>added|removed|changed)(?:\[(?P<index>\d+)\])?$'
)
_DB_VERBS = {"added": "inserts", "removed": "deletes", "changed": "updates"}


def _row_ids(rows: Any) -> str:
    rows = rows if isinstance(rows, list) else [rows]
    ids = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        source = row.get("key") if isinstance(row.get("key"), dict) and "before" in row else row
        for key in ("id", "uuid", "pk", "key", "slug", "rowid"):
            if (
                isinstance(source, dict)
                and key in source
                and not isinstance(source[key], (dict, list))
            ):
                ids.append(f"{source[key]}")
                break
    if not ids:
        return ""
    label = "id" if len(ids) == 1 else "ids"
    shown = ", ".join(ids[:5]) + (", …" if len(ids) > 5 else "")
    return f" ({label} {shown})"


def _db_summary(change: Change) -> str | None:
    m = _DB_OP.match(change.path)
    if not m or change.kind not in ("added", "removed"):
        return None
    table = m.group("table").strip('[]"')
    verb = _DB_VERBS[m.group("op")]
    rows = change.after if change.kind == "added" else change.before
    if m.group("index") is not None:
        rows = [rows]
    n = len(rows) if isinstance(rows, list) else 1
    what = f"{n} row{'s' if n != 1 else ''} in {table}{_row_ids(rows)}"
    if change.kind == "added":
        return f"now also {verb} {what}"
    return f"no longer {verb} {what}"


def change_summary(change: Change) -> str:
    """One line describing a change, without colour."""
    path = change.path
    db_text = _db_summary(change)
    if db_text:
        return db_text
    if path.startswith("db.") and path.count(".") == 1 and "[" not in path:
        table = path[3:]
        if change.kind == "added":
            return f"now also writes to {table} (it now will {_effect_summary(change.after)})"
        if change.kind == "removed":
            return f"no longer writes to {table} (it used to {_effect_summary(change.before)})"
    if change.kind == "changed":
        text = f"{short(change.before)} → {short(change.after)}"
        tb, ta = type_name(change.before), type_name(change.after)
        if tb != ta and change.before is not None and change.after is not None:
            text += f"   ({tb} became {ta})"
        return text
    if change.kind == "removed":
        return f"removed (was {short(change.before)})"
    if change.kind == "added":
        return f"new: {short(change.after)}"
    if change.kind == "reordered":
        if isinstance(change.before, list) and all(
            not isinstance(v, (dict, list)) for v in change.before
        ):
            return f"order changed: {short(change.before, 40)} → {short(change.after, 40)}"
        return "same items, different order"
    if change.kind == "text":
        n = sum(1 for line in change.lines if line[:2] in ("- ", "+ "))
        return f"text changed ({n} line{'s' if n != 1 else ''})"
    return change.kind


def _effect_summary(effect: Any) -> str:
    if not isinstance(effect, dict):
        return short(effect)
    parts = []
    for op, verb in (("added", "insert"), ("changed", "update"), ("removed", "delete")):
        rows = effect.get(op)
        if rows:
            parts.append(f"{verb} {len(rows)} row{'s' if len(rows) != 1 else ''}")
    if effect.get("created"):
        parts.append("create the table")
    if effect.get("dropped"):
        parts.append("drop the table")
    return ", ".join(parts) or "change it"


def app_error_parts(trace: str | None) -> tuple[str, str | None] | None:
    """``("ZeroDivisionError: division by zero", "shop/orders.py:42")`` from a traceback."""
    if not trace:
        return None
    lines = [line for line in trace.strip().splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1].strip()
    where = None
    for line in reversed(lines):
        m = re.match(r'\s*File "([^"]+)", line (\d+)', line)
        if m and "site-packages" not in m.group(1) and "/lib/python" not in m.group(1):
            where = f"{_relative(m.group(1))}:{m.group(2)}"
            break
    return last, where


def app_error_line(trace: str | None) -> str | None:
    parts = app_error_parts(trace)
    if parts is None:
        return None
    last, where = parts
    return f"{last} (at {where})" if where else last


def _relative(path: str) -> str:
    try:
        rel = os.path.relpath(path)
    except ValueError:  # different drive on Windows
        return path
    return path if rel.startswith("..") else rel


def _request_title(item: ExchangeResult) -> str:
    return f"#{item.index + 1} {item.request}"


# ---------------------------------------------------------------- terminal


def render(report: Report, console: Console, *, verbose: bool = False) -> None:
    for note in report.notes:
        console.print(f"[yellow]note:[/] {escape(note)}")
    if not report.tapes:
        console.print("No tapes yet. Record one with [bold]unbroken record NAME[/].")
        return
    width = max(len(t.name) for t in report.tapes)
    for tape in report.tapes:
        _render_tape(tape, console, width, verbose)
    console.print()
    console.print(_summary_line(report))
    hint = approve_hint(report)
    if hint:
        console.print(
            Text.assemble(
                "If these changes are intended, make them the new baseline:  ", (hint, "bold")
            )
        )


def _render_tape(tape: TapeResult, console: Console, width: int, verbose: bool) -> None:
    name = Text(tape.name.ljust(width), style="bold")
    if tape.error:
        console.print(
            Text.assemble("✗ ", name, "  ", ("could not be checked", "red bold")), style="red"
        )
        for line in tape.error.splitlines()[-20:]:
            console.print(Text("    " + line, style="red"))
        if tape.log:
            console.print(Text(f"    app output: {tape.log}", style="dim"))
        return
    if not tape.changed:
        plural = "s" if tape.total != 1 else ""
        console.print(
            Text.assemble(("✓ ", "green"), name, f"  {tape.total} request{plural}, all unchanged")
        )
        return
    console.print(
        Text.assemble(
            ("✗ ", "red"),
            name,
            "  ",
            (f"{len(tape.changed)} of {_n(tape.total, 'request')} changed", "red"),
        )
    )
    for item in tape.changed:
        console.print()
        status = ""
        if item.status_before != item.status_after:
            status = f"   {item.status_before} → {item.status_after}"
        console.print(Text.assemble("    ", (_request_title(item), "bold"), (status, "red bold")))
        err = app_error_parts(item.app_error)
        if err:
            console.print(
                Text.assemble("      ", ("app error  ", "red"), err[0]),
                overflow="ellipsis",
                no_wrap=True,
            )
            if err[1]:
                console.print(Text.assemble("                 ", (f"at {err[1]}", "dim")))
        label_width = min(max((len(c.path) for c in item.changes), default=0), 36)
        for change in item.changes:
            if change.path == "status":
                continue
            label = change.path if len(change.path) <= 36 else change.path[:35] + "…"
            console.print(
                Text.assemble(
                    "      ", (label.ljust(label_width), "yellow"), "  ", change_summary(change)
                ),
                overflow="ellipsis",
                no_wrap=True,
            )
            if change.kind == "text":
                lines = change.lines if verbose else change.lines[:MAX_TEXT_LINES]
                for line in lines:
                    style = (
                        "red"
                        if line.startswith("- ")
                        else "green"
                        if line.startswith("+ ")
                        else "dim"
                    )
                    console.print(
                        Text("        " + line, style=style), overflow="ellipsis", no_wrap=True
                    )
                if len(change.lines) > len(lines):
                    console.print(
                        Text(
                            f"        … {len(change.lines) - len(lines)} more lines (use --verbose)",
                            style="dim",
                        )
                    )


def _summary_line(report: Report) -> Text:
    changed, errors = report.changed, report.errors
    unchanged = len(report.tapes) - len(changed) - len(errors)
    parts: list[tuple[str, str]] = []
    if changed:
        n = sum(len(t.changed) for t in changed)
        parts.append(
            (
                f"{len(changed)} tape{'s' if len(changed) != 1 else ''} changed ({n} request{'s' if n != 1 else ''})",
                "red bold",
            )
        )
    if errors:
        parts.append((f"{len(errors)} could not be checked", "red bold"))
    if unchanged:
        parts.append((f"{unchanged} unchanged", "green"))
    text = Text()
    for i, (chunk, style) in enumerate(parts):
        if i:
            text.append(" · ")
        text.append(chunk, style=style)
    return text


def approve_hint(report: Report) -> str | None:
    names = [t.name for t in report.changed]
    if not names:
        return None
    if len(names) == len(report.tapes):
        return "unbroken approve"
    return "unbroken approve " + " ".join(names)


def render_plain(report: Report, *, verbose: bool = False) -> str:
    buffer = io.StringIO()
    console = Console(
        file=buffer, color_system=None, width=110, highlight=False, emoji=False, soft_wrap=False
    )
    render(report, console, verbose=verbose)
    return buffer.getvalue()


# ---------------------------------------------------------------- json


def render_json(report: Report) -> str:
    return json.dumps(report.to_json(), indent=2, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- markdown


def _md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _md_code(value: str) -> str:
    ticks = "``" if "`" in value else "`"
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{ticks}{pad}{value}{pad}{ticks}"


def render_markdown(report: Report) -> str:
    out: list[str] = []
    changed, errors = report.changed, report.errors
    if report.ok:
        total = sum(t.total for t in report.tapes)
        out.append(
            f"### unbroken: no behaviour changes ({_n(len(report.tapes), 'tape')}, {_n(total, 'request')})"
        )
    else:
        bits = []
        if changed:
            bits.append(f"{len(changed)} tape{'s' if len(changed) != 1 else ''} changed")
        if errors:
            bits.append(f"{len(errors)} could not be checked")
        out.append(f"### unbroken: {', '.join(bits)}")
    out.append("")
    for note in report.notes:
        out.append(f"> {note}")
        out.append("")
    for tape in report.tapes:
        if tape.error:
            out.append(f"#### ⚠️ `{tape.name}` could not be checked")
            out.append("")
            out.append("```")
            out.extend(tape.error.splitlines()[-20:])
            out.append("```")
            out.append("")
            continue
        if not tape.changed:
            out.append(f"#### ✅ `{tape.name}` · {_n(tape.total, 'request')} unchanged")
            out.append("")
            continue
        out.append(
            f"#### ❌ `{tape.name}` · {len(tape.changed)} of {_n(tape.total, 'request')} changed"
        )
        out.append("")
        for item in tape.changed:
            status = ""
            if item.status_before != item.status_after:
                status = f" · status {item.status_before} → {item.status_after}"
            out.append(f"**#{item.index + 1} {_md_code(item.request)}**{status}")
            out.append("")
            err = app_error_line(item.app_error)
            if err:
                out.append(f"App error: {_md_code(err)}")
                out.append("")
            rows = [c for c in item.changes if c.path != "status"]
            if rows:
                out.append("| where | what changed |")
                out.append("|---|---|")
                for change in rows:
                    out.append(f"| {_md_code(change.path)} | {_md_cell(change_summary(change))} |")
                out.append("")
            for change in rows:
                if change.kind == "text":
                    out.append("<details><summary>text diff</summary>")
                    out.append("")
                    out.append("```diff")
                    out.extend(_diff_marker(line) for line in change.lines[:80])
                    out.append("```")
                    out.append("</details>")
                    out.append("")
    hint = approve_hint(report)
    if hint:
        out.append(
            f"If these changes are intended, run {_md_code(hint)} and commit the updated tapes."
        )
    return "\n".join(out).rstrip() + "\n"


def _diff_marker(line: str) -> str:
    if line.startswith("- "):
        return "-" + line[2:]
    if line.startswith("+ "):
        return "+" + line[2:]
    return line


# ---------------------------------------------------------------- agents


def render_agent(report: Report) -> str:
    """Plain, explicit text for a coding agent that has to decide what to do next."""
    if report.changed:
        lines = [
            "unbroken: the API no longer behaves the way it did in the approved recordings.",
            "",
        ]
    else:
        lines = ["unbroken: the recorded API behaviour could not be checked.", ""]
    for tape in report.errors:
        lines.append(f"Tape {tape.name!r} could not be replayed:")
        lines.extend("  " + line for line in (tape.error or "").splitlines()[-12:])
        lines.append("")
    for tape in report.changed:
        for item in tape.changed:
            head = f"[{tape.name} #{item.index + 1}] {item.request}"
            if item.status_before != item.status_after:
                head += f": status {item.status_before} -> {item.status_after}"
            lines.append(head)
            err = app_error_line(item.app_error)
            if err:
                lines.append(f"  app error: {err}")
            for change in item.changes:
                if change.path == "status":
                    continue
                lines.append(f"  {change.path}: {change_summary(change)}")
                if change.kind == "text":
                    lines.extend("    " + line for line in change.lines[:15])
            lines.append("")
    lines.append("What to do:")
    if report.errors:
        lines.append(
            "- A tape that can't be replayed is often caused by the latest edits (for example the app no "
            "longer imports or starts). Fix that first; if it's a setup problem, tell the user."
        )
    if report.changed:
        lines.append(
            "- If you did not mean to change this behaviour, fix the code so these requests behave as before."
        )
    hint = approve_hint(report)
    if hint:
        lines.append(
            f"- If the change is intended, say so to the user and explain it; they can accept it with `{hint}`."
        )
    lines.append("- Do not edit files in the .unbroken/ folder to make this pass.")
    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "app_error_line",
    "change_summary",
    "render",
    "render_agent",
    "render_json",
    "render_markdown",
    "render_plain",
]
