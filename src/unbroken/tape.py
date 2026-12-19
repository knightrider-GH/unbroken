"""Tapes: the recorded requests, what they returned, and what they did to the database.

A tape is one JSON file in ``.unbroken/tapes/``. It is meant to be committed:
when you approve a behaviour change, the diff of the tape shows up in code
review next to the code that caused it.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, ConfigError

FORMAT_VERSION = 1


@dataclass
class Tape:
    name: str
    app: str
    recorded_at: str
    exchanges: list[dict[str, Any]] = field(default_factory=list)
    volatile: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=lambda: {"kind": "none"})
    settled: bool = False
    problem: str | None = None

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "unbroken": FORMAT_VERSION,
            "name": self.name,
            "app": self.app,
            "recorded_at": self.recorded_at,
            "state": self.state,
            "settled": self.settled,
        }
        if self.problem:
            data["problem"] = self.problem
        data["volatile"] = self.volatile
        data["exchanges"] = self.exchanges
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any], *, source: str = "tape") -> Tape:
        version = data.get("unbroken")
        if version != FORMAT_VERSION:
            raise ConfigError(
                f"{source} was written by a different version of unbroken (format {version!r}). "
                "Upgrade unbroken, or record the tape again."
            )
        try:
            return cls(
                name=data["name"],
                app=data.get("app", ""),
                recorded_at=data.get("recorded_at", ""),
                exchanges=list(data.get("exchanges", [])),
                volatile=list(data.get("volatile", [])),
                state=dict(data.get("state") or {"kind": "none"}),
                settled=bool(data.get("settled", False)),
                problem=data.get("problem"),
            )
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"{source} is damaged ({exc}). Record it again.") from None


def load_tape(config: Config, name: str) -> Tape:
    path = config.tape_path(name)
    if not path.is_file():
        available = list_tape_names(config)
        hint = (
            f" Available: {', '.join(available)}."
            if available
            else " Record one with `unbroken record NAME`."
        )
        raise ConfigError(f"There is no tape called {name!r}.{hint}")
    try:
        data = json.loads(path.read_text("utf-8"))
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON ({exc}). Was it edited by hand?") from None
    return Tape.from_json(
        data,
        source=str(path.relative_to(config.root) if path.is_relative_to(config.root) else path),
    )


def save_tape(config: Config, tape: Tape) -> Path:
    path = config.tape_path(tape.name)
    data = mask_secrets(tape.to_json(), secret_values(config))
    write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return path


def list_tape_names(config: Config) -> list[str]:
    if not config.tapes_dir.is_dir():
        return []
    return sorted(p.stem for p in config.tapes_dir.glob("*.json"))


def _default_mode() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


_FILE_MODE = _default_mode()


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, _FILE_MODE)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- secrets


def secret_values(config: Config) -> dict[str, str]:
    """``secrets = ["API_KEY"]`` -> ``{"API_KEY": "<value from the environment>"}``."""
    env = {**os.environ, **config.resolved_env()}
    values = {}
    for name in config.secrets:
        value = env.get(name)
        if value and len(value) >= 4:
            values[name] = value
    return values


def _walk_strings(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_walk_strings(v, fn) for v in value]
    if isinstance(value, dict):
        return {k: _walk_strings(v, fn) for k, v in value.items()}
    return value


def mask_secrets(value: Any, secrets: dict[str, str]) -> Any:
    if not secrets:
        return value
    ordered = sorted(secrets.items(), key=lambda kv: -len(kv[1]))

    def mask(text: str) -> str:
        for name, secret in ordered:
            if secret in text:
                text = text.replace(secret, "${" + name + "}")
        return text

    return _walk_strings(value, mask)


def unmask_secrets(value: Any, secrets: dict[str, str], names: list[str]) -> Any:
    if not names:
        return value
    missing = [n for n in names if n not in secrets]

    def unmask(text: str) -> str:
        if "${" not in text:
            return text
        for name in names:
            token = "${" + name + "}"
            if token in text:
                if name in missing:
                    raise ConfigError(
                        f"This tape uses the secret {name}, but it isn't set in the environment. "
                        f"Export {name} (or add it under [tool.unbroken.env]) and try again."
                    )
                text = text.replace(token, secrets[name])
        return text

    return _walk_strings(value, unmask)
