"""The three things unbroken does with a tape: settle it, check it, approve it."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, ConfigError
from .diff import Change, Comparer, Volatile, noise_patterns
from .exchange import describe_request
from .runner import RunResult, recovered_message, replay
from .tape import Tape, list_tape_names, load_tape, mask_secrets, save_tape, secret_values

SETTLE_GAP_SECONDS = 1.1  # so second-resolution timestamps and signed cookies differ between runs


@dataclass
class ExchangeResult:
    index: int
    request: str
    status_before: int | None
    status_after: int | None
    changes: list[Change]
    app_error: str | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "index": self.index + 1,
            "request": self.request,
            "status": {"before": self.status_before, "after": self.status_after},
            "changes": [c.to_json() for c in self.changes],
        }
        if self.app_error:
            data["app_error"] = self.app_error
        return data


@dataclass
class TapeResult:
    name: str
    total: int
    changed: list[ExchangeResult] = field(default_factory=list)
    error: str | None = None
    log: Path | None = None
    actual: list[dict[str, Any]] = field(default_factory=list, repr=False)
    started: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None and not self.changed

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tape": self.name,
            "requests": self.total,
            "ok": self.ok,
            "changed": [c.to_json() for c in self.changed],
        }
        if self.error:
            data["error"] = self.error
            if self.log:
                data["log"] = str(self.log)
        return data


@dataclass
class Report:
    tapes: list[TapeResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(t.ok for t in self.tapes)

    @property
    def errors(self) -> list[TapeResult]:
        return [t for t in self.tapes if t.error]

    @property
    def changed(self) -> list[TapeResult]:
        return [t for t in self.tapes if not t.error and t.changed]

    @property
    def exit_code(self) -> int:
        if self.errors:
            return 2
        if self.changed:
            return 1
        return 0

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tapes": [t.to_json() for t in self.tapes],
            "notes": self.notes,
        }

    def text(self) -> str:
        from .report import render_plain

        return render_plain(self)


@dataclass
class SettleOutcome:
    volatile: list[str] = field(default_factory=list)
    error: str | None = None
    log: Path | None = None
    flaky: list[tuple[int, str]] = field(default_factory=list)
    drift: list[tuple[int, list[Change]]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.error is None and not self.flaky and not self.drift


def resolve_names(config: Config, names: list[str] | tuple[str, ...]) -> list[str]:
    available = list_tape_names(config)
    if not names:
        return available
    missing = [n for n in names if n not in available]
    if missing:
        hint = f" Available: {', '.join(available)}." if available else ""
        raise ConfigError(f"No tape called {', '.join(map(repr, missing))}.{hint}")
    return list(dict.fromkeys(names))


def _masked(config: Config, exchanges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    secrets = secret_values(config)
    return mask_secrets(exchanges, secrets) if secrets else exchanges


def _run_failure(result: RunResult, tape: Tape) -> str:
    message = result.error or "the replay failed"
    if result.failed_at is not None and 0 <= result.failed_at < len(tape.exchanges):
        req = describe_request(tape.exchanges[result.failed_at]["request"])
        message = f"While replaying request #{result.failed_at + 1} ({req}):\n{message}"
    return message


# ---------------------------------------------------------------- settle


def settle(config: Config, tape: Tape, *, lenient: bool = False) -> SettleOutcome:
    """Replay a freshly recorded tape twice to learn which values vary on their own.

    * Values that differ between the two replays are noise: tokens, random ids,
      anything time-based. They become the tape's ``volatile`` list.
    * Values that differ between the recording and the replays, but not between
      the replays, mean the replay doesn't start from the same place the
      recording did. That's a setup problem, not noise, so it is reported
      instead of being hidden (unless ``lenient``).
    """
    runs = replay(config, tape, runs=2, min_gap=SETTLE_GAP_SECONDS)
    failed = next((r for r in runs if not r.ok), None)
    if failed is not None or len(runs) < 2:
        result = failed or runs[-1]
        return SettleOutcome(error=_run_failure(result, tape), log=result.log)
    first, second = (_masked(config, r.exchanges) for r in runs)
    outcome = SettleOutcome()
    learned: list[str] = []
    for i, (a, b) in enumerate(zip(first, second)):
        changes = Comparer(Volatile(config.ignore)).compare_exchanges(a, b)
        for change in changes:
            if change.path == "status":
                outcome.flaky.append(
                    (i, f"returned {change.before} on one replay and {change.after} on the next")
                )
        learned.extend(noise_patterns(c for c in changes if c.path != "status"))
    volatile = Volatile([*tape.volatile, *learned])
    with_config = Volatile([*volatile.patterns, *config.ignore])
    for i, (recorded, replayed) in enumerate(zip(tape.exchanges, first)):
        drift = Comparer(with_config).compare_exchanges(recorded, replayed)
        if not drift:
            continue
        if lenient and not any(c.path == "status" for c in drift):
            for pattern in noise_patterns(drift):
                volatile.add(pattern)
            continue
        outcome.drift.append((i, drift))
    outcome.volatile = volatile.patterns
    outcome.log = runs[-1].log
    return outcome


def apply_settle(config: Config, tape: Tape, outcome: SettleOutcome) -> None:
    if outcome.ok:
        tape.volatile = outcome.volatile
        tape.settled = True
        tape.problem = None
    else:
        tape.settled = False
        tape.problem = settle_problem_text(tape, outcome)
    save_tape(config, tape)


def settle_problem_text(tape: Tape, outcome: SettleOutcome) -> str:
    if outcome.error:
        return "Replaying failed: " + outcome.error.splitlines()[-1]
    if outcome.flaky:
        i, what = outcome.flaky[0]
        return f"Request #{i + 1} ({describe_request(tape.exchanges[i]['request'])}) {what}."
    if outcome.drift:
        i, changes = outcome.drift[0]
        paths = ", ".join(c.path for c in changes[:3])
        return (
            f"Request #{i + 1} ({describe_request(tape.exchanges[i]['request'])}) answers differently on "
            f"replay than when it was recorded ({paths}), even though the code hasn't changed."
        )
    return ""


# ---------------------------------------------------------------- check


def check_tape(config: Config, tape: Tape) -> TapeResult:
    result = TapeResult(name=tape.name, total=len(tape.exchanges), started=time.monotonic())
    if not tape.settled:
        if tape.problem:
            result.error = (
                tape.problem
                + f"\nFix the setup, then run `unbroken settle {tape.name}` on the code it was recorded with."
            )
        else:
            result.error = (
                "Recording stopped before this tape was settled.\n"
                f"Run `unbroken settle {tape.name}` on the code it was recorded with."
            )
        return result
    try:
        run = replay(config, tape, runs=1)[0]
    except ConfigError as exc:
        result.error = str(exc)
        return result
    if not run.ok:
        result.error = _run_failure(run, tape)
        result.log = run.log
        return result
    result.log = run.log
    actual = _masked(config, run.exchanges)
    result.actual = actual
    volatile = Volatile([*tape.volatile, *config.ignore])
    for i, (expected, got) in enumerate(zip(tape.exchanges, actual)):
        changes = Comparer(volatile).compare_exchanges(expected, got)
        if changes:
            result.changed.append(
                ExchangeResult(
                    index=i,
                    request=describe_request(expected["request"]),
                    status_before=expected.get("response", {}).get("status"),
                    status_after=got.get("response", {}).get("status"),
                    changes=changes,
                    app_error=got.get("app_error"),
                )
            )
    return result


def check(config: Config, names: list[str] | tuple[str, ...] = ()) -> Report:
    report = Report()
    note = recovered_message(config)
    if note:
        report.notes.append(note)
    for name in resolve_names(config, names):
        try:
            tape = load_tape(config, name)
        except ConfigError as exc:
            report.tapes.append(TapeResult(name=name, total=0, error=str(exc)))
            continue
        report.tapes.append(check_tape(config, tape))
    return report


# ---------------------------------------------------------------- approve


def approve_tape(config: Config, tape: Tape, checked: TapeResult) -> SettleOutcome:
    """Make the behaviour seen in ``checked`` the new expected behaviour."""
    if checked.error or not checked.actual:
        return SettleOutcome(error=checked.error or "nothing to approve")
    elapsed = time.monotonic() - checked.started
    if elapsed < SETTLE_GAP_SECONDS:
        time.sleep(SETTLE_GAP_SECONDS - elapsed)
    second = replay(config, tape, runs=1)[0]
    if not second.ok:
        return SettleOutcome(error=_run_failure(second, tape), log=second.log)
    first = checked.actual
    again = _masked(config, second.exchanges)
    outcome = SettleOutcome()
    learned: list[str] = []
    for i, (a, b) in enumerate(zip(first, again)):
        changes = Comparer(Volatile(config.ignore)).compare_exchanges(a, b)
        for change in changes:
            if change.path == "status":
                outcome.flaky.append(
                    (i, f"returned {change.before} on one replay and {change.after} on the next")
                )
        learned.extend(noise_patterns(c for c in changes if c.path != "status"))
    if outcome.flaky:
        return outcome
    tape.exchanges = [{k: v for k, v in ex.items() if k != "app_error"} for ex in first]
    tape.volatile = Volatile([*tape.volatile, *learned]).patterns
    tape.settled = True
    tape.problem = None
    save_tape(config, tape)
    outcome.volatile = tape.volatile
    return outcome
