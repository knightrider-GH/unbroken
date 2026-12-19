"""Command line interface."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

import click
from rich.console import Console
from rich.text import Text

from . import __version__
from .config import Config, ConfigError, load_config, validate_tape_name

console = Console(highlight=False)
err_console = Console(stderr=True, highlight=False)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def fail(message: str, code: int = 2) -> NoReturn:
    err_console.print(Text.assemble(("error: ", "red bold"), message))
    sys.exit(code)


def get_config(ctx: click.Context) -> Config:
    project = ctx.obj.get("project") if ctx.obj else None
    try:
        return load_config(Path(project) if project else None)
    except ConfigError as exc:
        fail(str(exc))


class Group(click.Group):
    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ConfigError as exc:
            fail(str(exc))


@click.group(cls=Group, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-V", "--version", prog_name="unbroken")
@click.option(
    "-C",
    "--project",
    type=click.Path(file_okay=False, exists=True),
    help="Run as if started in this folder.",
)
@click.pass_context
def cli(ctx: click.Context, project: str | None) -> None:
    """Record how your web API behaves, then find out when a change alters it.

    \b
    Typical flow:
      unbroken init               find your app and write the settings
      unbroken record checkout    use the app; every request is saved to a tape
      unbroken check              replay the tapes and show what behaves differently
      unbroken approve            accept intended changes as the new baseline
    """
    ctx.ensure_object(dict)
    ctx.obj["project"] = project


# ---------------------------------------------------------------- init


@cli.command()
@click.option(
    "--app", "app_spec", help='Import path of the app, e.g. "app:app" or "myapp:create_app()".'
)
@click.option("--database", help='Database to watch, e.g. "sqlite:///instance/app.db".')
@click.option("--no-database", is_flag=True, help="Don't watch a database.")
@click.option("-y", "--yes", is_flag=True, help="Accept what was detected without asking.")
@click.pass_context
def init(
    ctx: click.Context, app_spec: str | None, database: str | None, no_database: bool, yes: bool
) -> None:
    """Find your app and database, and write the settings."""
    from .config import find_config_file
    from .init import (
        ensure_gitignore,
        find_apps,
        find_sqlite_files,
        render_settings,
        sqlite_url,
        write_settings,
    )

    root = Path(ctx.obj.get("project") or Path.cwd()).resolve()
    existing = find_config_file(root)
    if existing is not None and existing[0].parent == root:
        console.print(Text(f"unbroken is already set up here (see {existing[0].name})."))
        return

    interactive = sys.stdin.isatty() and not yes
    pythonpath = None
    if not app_spec:
        apps = find_apps(root)
        if not apps:
            if not interactive:
                fail(
                    'Couldn\'t find a Flask, FastAPI, Starlette or Django app. Pass it with --app "module:app".'
                )
            app_spec = click.prompt(
                "Couldn't find the app automatically. Import path (module:attribute)"
            )
        elif len(apps) == 1 or not interactive:
            app_spec, pythonpath = apps[0].spec, apps[0].pythonpath
            console.print(
                Text.assemble(
                    "Found app ",
                    (app_spec, "bold"),
                    f" ({apps[0].framework}, {apps[0].file.relative_to(root)})",
                )
            )
        else:
            console.print("Found more than one app:")
            for i, cand in enumerate(apps, 1):
                console.print(
                    Text(f"  {i}. {cand.spec}  ({cand.framework}, {cand.file.relative_to(root)})")
                )
            choice = click.prompt(
                "Which one should unbroken use?", type=click.IntRange(1, len(apps)), default=1
            )
            app_spec, pythonpath = apps[choice - 1].spec, apps[choice - 1].pythonpath

    if no_database:
        database = None
    elif not database:
        dbs = find_sqlite_files(root)
        if dbs:
            url = sqlite_url(dbs[0], root)
            use = True
            if interactive:
                use = click.confirm(
                    f"Watch the SQLite database {dbs[0].relative_to(root)}?", default=True
                )
            if use:
                database = url
                console.print(Text.assemble("Watching database ", (url, "bold")))

    assert app_spec is not None
    written = write_settings(
        root,
        render_settings(app_spec, database, pythonpath, table=True),
        render_settings(app_spec, database, pythonpath, table=False),
    )
    console.print(Text.assemble(("✓ ", "green"), f"Settings written to {written.name}"))
    if ensure_gitignore(root, ".unbroken"):
        console.print(Text.assemble(("✓ ", "green"), "Added .unbroken/tmp/ to .gitignore"))
    console.print()
    console.print("Next, record a tape while you use the app:")
    console.print(Text("  unbroken record smoke", style="bold"))


# ---------------------------------------------------------------- record


@cli.command()
@click.argument("name")
@click.option(
    "--port", default=8000, show_default=True, help="Port to serve the app on while recording."
)
@click.option("--host", default="127.0.0.1", show_default=True, help="Interface to listen on.")
@click.option(
    "--run",
    "run_cmd",
    metavar="COMMAND",
    help="Run this command against the app, then stop (it gets $UNBROKEN_URL).",
)
@click.option("--force", is_flag=True, help="Record over an existing tape.")
@click.option(
    "--lenient",
    is_flag=True,
    help="Treat values that differ between recording and replay as noise.",
)
@click.pass_context
def record(
    ctx: click.Context,
    name: str,
    port: int,
    host: str,
    run_cmd: str | None,
    force: bool,
    lenient: bool,
) -> None:
    """Serve the app and save every request to a tape called NAME.

    Use the app as usual (browser, frontend, curl, Postman) and press Ctrl+C
    when done. With --run, a script or test suite drives the app instead and
    recording stops when it finishes.
    """
    from .core import apply_settle, settle
    from .tape import load_tape

    config = get_config(ctx)
    validate_tape_name(name)
    if config.tape_path(name).exists() and not force:
        fail(f"A tape called {name!r} already exists. Use --force to record over it.")

    # The app is served from a child process. Once it exits, every file the app had
    # open (its database above all) is closed, which Windows needs before the replays
    # can put the starting data back.
    args = [sys.executable, "-m", "unbroken", "-C", str(config.root), "_record", name]
    args += ["--port", str(port), "--host", host]
    if run_cmd:
        args += ["--run", run_cmd]
    if force:
        args.append("--force")
    code = _run_child(args)
    if code == NOTHING_RECORDED:
        return
    if code != 0:
        sys.exit(code)

    tape = load_tape(config, name)
    n = len(tape.exchanges)
    console.print()
    console.print(
        f"Saved {_plural(n, 'request')}. Replaying twice to learn what varies on its own…"
    )
    outcome = settle(config, tape, lenient=lenient)
    apply_settle(config, tape, outcome)
    _report_settle(config, tape, outcome, after_record=True)
    if not outcome.ok:
        sys.exit(2)


NOTHING_RECORDED = 4


def _run_child(args: list[str]) -> int:
    """Run the recording process and wait for it; stopping it is the child's job."""
    proc = subprocess.Popen(args)
    # Ctrl+C and, on Windows, Ctrl+Break reach both processes. The child stops recording;
    # this process keeps going so it can settle the tape afterwards.
    previous = {}
    for name in ("SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            previous[sig] = signal.signal(sig, signal.SIG_IGN)
    try:
        while True:
            try:
                return proc.wait()
            except KeyboardInterrupt:
                continue
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@cli.command(name="_record", hidden=True)
@click.argument("name")
@click.option("--port", default=8000)
@click.option("--host", default="127.0.0.1")
@click.option("--run", "run_cmd")
@click.option("--force", is_flag=True)
@click.pass_context
def record_child(
    ctx: click.Context, name: str, port: int, host: str, run_cmd: str | None, force: bool
) -> None:
    """Internal: serve and record the app. Used by `unbroken record`."""
    from .recorder import record as do_record

    config = get_config(ctx)
    tape = do_record(config, name, host=host, port=port, run=run_cmd, force=force, console=console)
    sys.exit(0 if tape is not None else NOTHING_RECORDED)


def _report_settle(config: Config, tape: Any, outcome: Any, *, after_record: bool) -> None:
    from .core import settle_problem_text
    from .diff import short

    if outcome.ok:
        noise = [p for p in outcome.volatile if not p.startswith("line:")]
        lines = len(outcome.volatile) - len(noise)
        console.print(
            Text.assemble(
                ("✓ ", "green"),
                "Tape ",
                (tape.name, "bold"),
                f" is ready ({_plural(len(tape.exchanges), 'request')}).",
            )
        )
        if outcome.volatile:
            shown = ", ".join(noise[:4]) + (", …" if len(noise) > 4 else "")
            bits = []
            if noise:
                bits.append(f"{len(noise)} value{'s' if len(noise) != 1 else ''} ({shown})")
            if lines:
                bits.append(f"{lines} text line{'s' if lines != 1 else ''}")
            console.print(
                Text(
                    f"  These vary between runs and will be ignored: {' and '.join(bits)}.",
                    style="dim",
                )
            )
        if after_record:
            console.print()
            console.print("Now change your code (or let your agent loose), then run:")
            console.print(Text("  unbroken check", style="bold"))
        return

    console.print(
        Text.assemble(
            ("✗ ", "red"), "Tape ", (tape.name, "bold"), (" doesn't replay reliably yet.", "red")
        )
    )
    console.print(Text("  " + settle_problem_text(tape, outcome), style="red"))
    if outcome.error:
        console.print()
        for line in outcome.error.splitlines()[-15:]:
            console.print(Text("  " + line, style="dim"))
        if outcome.log:
            console.print(Text(f"  app output: {outcome.log}", style="dim"))
    elif outcome.drift:
        for index, changes in outcome.drift[:3]:
            console.print(Text(f"  #{index + 1}", style="bold"))
            for change in changes[:5]:
                console.print(
                    Text(
                        f"    {change.path}: {short(change.before)} when recorded, {short(change.after)} on replay"
                    )
                )
        console.print()
        console.print("  Usual causes: a random SECRET_KEY made at each start, a missing")
        console.print("  `reset` hook, data written by another process, or outside services.")
        console.print("  If these values are simply meant to differ, run:")
        console.print(f"    [bold]unbroken settle {tape.name} --lenient[/]")
    elif outcome.flaky:
        console.print("  The same request gives a different status code from one run to the")
        console.print("  next, so it can't be a baseline. Make the endpoint deterministic first.")
    console.print(
        f"  Once fixed, run [bold]unbroken settle {tape.name}[/] on the code it was recorded with."
    )


# ---------------------------------------------------------------- settle


@cli.command()
@click.argument("name")
@click.option(
    "--lenient",
    is_flag=True,
    help="Treat values that differ between recording and replay as noise.",
)
@click.pass_context
def settle(ctx: click.Context, name: str, lenient: bool) -> None:
    """Replay a tape twice to learn which values change on their own.

    Runs automatically after `record`. Run it yourself after fixing whatever
    stopped a tape from replaying reliably.
    """
    from .core import apply_settle
    from .core import settle as do_settle
    from .tape import load_tape

    config = get_config(ctx)
    tape = load_tape(config, name)
    console.print(f"Replaying {name} twice…")
    outcome = do_settle(config, tape, lenient=lenient)
    apply_settle(config, tape, outcome)
    _report_settle(config, tape, outcome, after_record=False)
    if not outcome.ok:
        sys.exit(2)


# ---------------------------------------------------------------- check

FORMATS = ["text", "json", "markdown", "agent"]


@cli.command(short_help="Replay tapes and report what behaves differently.")
@click.argument("tapes", nargs=-1)
@click.option(
    "-f",
    "--format",
    "fmt",
    type=click.Choice(FORMATS),
    default="text",
    show_default=True,
    help="Output format.",
)
@click.option("-v", "--verbose", is_flag=True, help="Show full text diffs.")
@click.option("--hook", is_flag=True, hidden=True, help="Run as a Claude Code Stop hook.")
@click.pass_context
def check(ctx: click.Context, tapes: tuple[str, ...], fmt: str, verbose: bool, hook: bool) -> None:
    """Replay tapes and report any request that now behaves differently.

    Exit status: 0 nothing changed, 1 behaviour changed, 2 a tape couldn't be checked.
    """
    from .core import check as do_check
    from .report import render, render_agent, render_json, render_markdown

    if hook:
        _run_hook(ctx, tapes)
        return
    config = get_config(ctx)
    report = do_check(config, tapes)
    if fmt == "json":
        click.echo(render_json(report))
    elif fmt == "markdown":
        click.echo(render_markdown(report), nl=False)
    elif fmt == "agent":
        click.echo(
            render_agent(report) if not report.ok else "unbroken: no behaviour changes.\n", nl=False
        )
    else:
        render(report, console, verbose=verbose)
    _github_summary(report)
    sys.exit(report.exit_code)


def _github_summary(report: Any) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    from .report import render_markdown

    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(render_markdown(report) + "\n")
    except OSError:
        pass


def _run_hook(ctx: click.Context, tapes: tuple[str, ...]) -> None:
    from .core import check as do_check
    from .hooks import fingerprint, read_hook_input, remember_pass, unchanged_since_last_pass
    from .report import render_agent

    payload = read_hook_input()
    if payload.get("stop_hook_active"):
        sys.exit(0)  # we already blocked once this turn; let the agent finish
    try:
        config = load_config(Path(ctx.obj.get("project")) if ctx.obj.get("project") else None)
    except ConfigError:
        sys.exit(0)  # not an unbroken project: stay out of the way
    current = fingerprint(config)
    if unchanged_since_last_pass(config, current):
        sys.exit(0)
    try:
        report = do_check(config, tapes)
    except ConfigError as exc:
        print(f"unbroken: {exc}", file=sys.stderr)
        sys.exit(1)
    if report.ok:
        remember_pass(config, current)
        sys.exit(0)
    print(render_agent(report), file=sys.stderr)
    sys.exit(2)


# ---------------------------------------------------------------- approve


@cli.command()
@click.argument("tapes", nargs=-1)
@click.option("-y", "--yes", is_flag=True, help="Don't ask for confirmation.")
@click.pass_context
def approve(ctx: click.Context, tapes: tuple[str, ...], yes: bool) -> None:
    """Accept the current behaviour as the new baseline.

    Replays the tapes, shows what changed, and after you confirm, updates the
    tapes. Commit them so the change is reviewed with the code that caused it.
    """
    from .core import approve_tape
    from .core import check as do_check
    from .report import render
    from .tape import load_tape

    config = get_config(ctx)
    report = do_check(config, tapes)
    render(report, console)
    changed = report.changed
    if not changed:
        if report.errors:
            sys.exit(2)
        console.print("\nNothing to approve.")
        return
    names = ", ".join(t.name for t in changed)
    if not yes:
        if not sys.stdin.isatty():
            fail("Run with --yes to approve without a prompt.")
        console.print()
        if not click.confirm(f"Accept the new behaviour for {names}?", default=False):
            console.print("Nothing was changed.")
            sys.exit(1)
    problems = 0
    for result in changed:
        tape = load_tape(config, result.name)
        outcome = approve_tape(config, tape, result)
        if outcome.ok:
            console.print(Text.assemble(("✓ ", "green"), "Updated ", (tape.name, "bold")))
        else:
            problems += 1
            why = outcome.error or "; ".join(f"#{i + 1} {w}" for i, w in outcome.flaky)
            console.print(Text.assemble(("✗ ", "red"), f"{tape.name} was not updated: ", why))
    if problems:
        sys.exit(2)
    console.print(
        Text(
            f"\nCommit {config.dir}/tapes/ so the new baseline is part of the change.", style="dim"
        )
    )


# ---------------------------------------------------------------- migrate


@cli.command(short_help="Run a schema migration on each tape's saved data.")
@click.argument("command")
@click.argument("tapes", nargs=-1)
@click.pass_context
def migrate(ctx: click.Context, command: str, tapes: tuple[str, ...]) -> None:
    """Run a migration COMMAND against each tape's saved SQLite database.

    \b
    After changing your schema, bring the tapes' starting data along:
      unbroken migrate "alembic upgrade head"
      unbroken migrate "python manage.py migrate"
    Then run `unbroken check`; approve whatever the new schema changes on purpose.
    """
    from .core import resolve_names
    from .runner import migrate_seed
    from .tape import load_tape, save_tape

    config = get_config(ctx)
    names = resolve_names(config, tapes)
    done = 0
    for name in names:
        tape = load_tape(config, name)
        code, output = migrate_seed(config, tape, command)
        if code == -1:
            console.print(Text(f"- {name}: {output}, skipped", style="dim"))
            continue
        if code != 0:
            console.print(Text.assemble(("✗ ", "red"), f"{name}: the command failed (exit {code})"))
            for line in output.splitlines()[-15:]:
                console.print(Text("    " + line, style="dim"))
            sys.exit(2)
        save_tape(config, tape)
        done += 1
        console.print(Text.assemble(("✓ ", "green"), f"{name}: seed updated"))
    if done:
        console.print("\nNow run [bold]unbroken check[/] to see what the new schema changes.")


# ---------------------------------------------------------------- list / show


@cli.command(name="list")
@click.pass_context
def list_cmd(ctx: click.Context) -> None:
    """List recorded tapes."""
    from .tape import list_tape_names, load_tape
    from .timeequiv import parse_at

    config = get_config(ctx)
    names = list_tape_names(config)
    if not names:
        console.print("No tapes yet. Record one with [bold]unbroken record NAME[/].")
        return
    width = max(len(n) for n in names)
    for name in names:
        try:
            tape = load_tape(config, name)
        except ConfigError as exc:
            console.print(Text.assemble((name.ljust(width), "bold"), "  ", (str(exc), "red")))
            continue
        at = parse_at(tape.recorded_at)
        when = at.strftime("%d %b %Y %H:%M") if at else "?"
        n = len(tape.exchanges)
        bits = [f"{n} request{'s' if n != 1 else ''}".ljust(13), f"recorded {when}"]
        if tape.state.get("kind") == "sqlite":
            bits.append("sqlite seed")
        elif tape.state.get("kind") == "reset":
            bits.append("reset hook")
        line = Text.assemble((name.ljust(width), "bold"), "  ", "   ".join(bits))
        if not tape.settled:
            line.append("   needs `unbroken settle`", style="yellow")
        console.print(line)


@cli.command()
@click.argument("name")
@click.argument("number", type=int, required=False)
@click.pass_context
def show(ctx: click.Context, name: str, number: int | None) -> None:
    """Show the requests in a tape, or one of them in full."""
    from .exchange import describe_request
    from .http import get_header
    from .state import summarize_effects
    from .tape import load_tape

    config = get_config(ctx)
    tape = load_tape(config, name)
    if number is not None:
        if not 1 <= number <= len(tape.exchanges):
            fail(
                f"{name} has {len(tape.exchanges)} requests; pick a number from 1 to {len(tape.exchanges)}."
            )
        click.echo(json.dumps(tape.exchanges[number - 1], indent=2, ensure_ascii=False))
        return
    console.print(
        Text.assemble((tape.name, "bold"), f" · {len(tape.exchanges)} requests · app {tape.app}")
    )
    if tape.volatile:
        shown = [p if len(p) <= 60 else p[:59] + "…" for p in tape.volatile]
        console.print(Text(f"ignored as noise: {', '.join(shown)}", style="dim"), overflow="fold")
    for i, ex in enumerate(tape.exchanges, 1):
        resp = ex.get("response", {})
        ctype = (get_header(resp.get("headers", {}), "content-type") or "").split(";")[0]
        line = Text.assemble(
            (f"{i:>3}  ", "dim"),
            describe_request(ex["request"]),
            "  ",
            (str(resp.get("status")), "bold"),
            (f"  {ctype}" if ctype else "", "dim"),
        )
        effects = summarize_effects(ex.get("db"))
        if effects:
            line.append(f"  db: {effects}", style="cyan")
        console.print(line, overflow="ellipsis", no_wrap=True)


# ---------------------------------------------------------------- coverage


@cli.command()
@click.pass_context
def coverage(ctx: click.Context) -> None:
    """Show which routes your tapes exercise, and which they don't."""
    from .runner import ReplayFailed, routes
    from .tape import list_tape_names, load_tape

    config = get_config(ctx)
    requests: list[dict[str, Any]] = []
    for name in list_tape_names(config):
        requests.extend(e["request"] for e in load_tape(config, name).exchanges)
    try:
        data = routes(config, requests)
    except ReplayFailed as exc:
        fail(str(exc))
    if not data.get("routes"):
        console.print(
            f"Route coverage isn't available for this kind of app ({data.get('framework')})."
        )
        return
    hits: dict[str, int] = {}
    for key in data["matches"]:
        if key:
            hits[key] = hits.get(key, 0) + 1
    rows = data["routes"]
    method_w = max(len(r["method"]) for r in rows)
    path_w = min(max(len(r["path"]) for r in rows), 60)
    covered = 0
    console.print(Text(f"Routes in your {data['framework']} app\n", style="bold"))
    for r in sorted(rows, key=lambda r: (r["path"], r["method"])):
        key = f"{r['method']} {r['path']}"
        n = hits.get(key, 0)
        covered += bool(n)
        mark = ("✓ ", "green") if n else ("· ", "dim")
        note = (f"{n} request{'s' if n != 1 else ''}", "") if n else ("not recorded", "yellow")
        console.print(
            Text.assemble(
                "  ", mark, r["method"].ljust(method_w), "  ", r["path"].ljust(path_w), "  ", note
            )
        )
    console.print(f"\n{covered} of {len(rows)} routes covered.")


# ---------------------------------------------------------------- hooks


@cli.group(short_help="Run checks when Claude Code finishes a turn.")
def hook() -> None:
    """Run checks automatically when a coding agent finishes (Claude Code)."""


@hook.command("install")
@click.option(
    "--shared",
    is_flag=True,
    help="Write .claude/settings.json (committed) instead of settings.local.json.",
)
@click.pass_context
def hook_install(ctx: click.Context, shared: bool) -> None:
    """Add a Claude Code Stop hook that runs `unbroken check`."""
    from .hooks import install

    config = get_config(ctx)
    try:
        path, changed = install(config.root, shared=shared)
    except ValueError as exc:
        fail(str(exc))
    rel = path.relative_to(config.root)
    if not changed:
        console.print(f"The hook is already in {rel}.")
        return
    console.print(Text.assemble(("✓ ", "green"), f"Added a Stop hook to {rel}."))
    console.print("When Claude Code finishes a turn, unbroken will replay your tapes. If")
    console.print("behaviour changed, the report goes back to Claude so it can fix the code")
    console.print("or explain the change.")


@hook.command("uninstall")
@click.option(
    "--shared",
    is_flag=True,
    help="Remove from .claude/settings.json instead of settings.local.json.",
)
@click.pass_context
def hook_uninstall(ctx: click.Context, shared: bool) -> None:
    """Remove the Claude Code hook."""
    from .hooks import uninstall

    config = get_config(ctx)
    try:
        path, changed = uninstall(config.root, shared=shared)
    except ValueError as exc:
        fail(str(exc))
    rel = path.relative_to(config.root)
    console.print(f"Removed the hook from {rel}." if changed else f"No unbroken hook in {rel}.")


def main() -> None:
    # Old Windows code pages can't print ✓ and ✗; degrade to "?" rather than crash.
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding and encoding != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (AttributeError, ValueError):
                pass
    try:
        cli(prog_name="unbroken")
    except KeyboardInterrupt:
        err_console.print("\nInterrupted.")
        sys.exit(130)


if __name__ == "__main__":
    main()
