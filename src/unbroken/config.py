"""Finding and validating the project configuration.

Settings live in ``pyproject.toml`` under ``[tool.unbroken]``, or in a
standalone ``unbroken.toml`` (same keys, no table header). The directory
holding that file is the project root; every relative path is resolved
from there.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

CONFIG_FILE = "unbroken.toml"

DEFAULT_EXCLUDE = [
    "/favicon.ico",
    "/static/*",
    "/__debug__/*",
    "/_debug_toolbar/*",
]

TAPE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ConfigError(Exception):
    """Raised when the configuration is missing or wrong. The message is shown as-is."""


@dataclass
class Config:
    root: Path
    source: Path
    app: str
    interface: str | None = None
    database: str | None = None
    reset: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    pythonpath: list[str] = field(default_factory=list)
    dir: str = ".unbroken"
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    ignore: list[str] = field(default_factory=list)
    ignore_tables: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    timeout: float = 120.0
    max_body: int = 262_144
    max_rows: int = 20_000

    @property
    def data_dir(self) -> Path:
        return (self.root / self.dir).resolve()

    @property
    def tapes_dir(self) -> Path:
        return self.data_dir / "tapes"

    @property
    def seeds_dir(self) -> Path:
        return self.data_dir / "seeds"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    def tape_path(self, name: str) -> Path:
        return self.tapes_dir / f"{name}.json"

    def python_paths(self) -> list[str]:
        paths = [str(self.root)]
        for p in self.pythonpath:
            path = Path(p)
            paths.append(str(path if path.is_absolute() else (self.root / path).resolve()))
        return paths

    def resolved_env(self) -> dict[str, str]:
        return {k: os.path.expandvars(v) for k, v in self.env.items()}


_SCHEMA: dict[str, type | tuple[type, ...]] = {
    "app": str,
    "interface": str,
    "database": str,
    "reset": str,
    "env": dict,
    "pythonpath": list,
    "dir": str,
    "exclude": list,
    "ignore": list,
    "ignore_tables": list,
    "secrets": list,
    "timeout": (int, float),
    "max_body": int,
    "max_rows": int,
}


def find_config_file(start: Path | None = None) -> tuple[Path, dict[str, Any]] | None:
    """Walk up from ``start`` looking for unbroken settings."""
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        standalone = folder / CONFIG_FILE
        if standalone.is_file():
            return standalone, _read_toml(standalone)
        pyproject = folder / "pyproject.toml"
        if pyproject.is_file():
            data = _read_toml(pyproject)
            section = data.get("tool", {}).get("unbroken")
            if section is not None:
                return pyproject, section
    return None


def load_config(start: Path | None = None) -> Config:
    found = find_config_file(start)
    if found is None:
        raise ConfigError(
            "No unbroken settings found here or in any parent folder.\n"
            "Run `unbroken init` in your project folder to create them."
        )
    path, raw = found
    return parse_config(raw, root=path.parent, source=path)


def parse_config(raw: dict[str, Any], *, root: Path, source: Path) -> Config:
    where = f"[tool.unbroken] in {source.name}" if source.name == "pyproject.toml" else source.name
    unknown = sorted(set(raw) - set(_SCHEMA))
    if unknown:
        raise ConfigError(
            f"Unknown setting(s) in {where}: {', '.join(unknown)}.\n"
            f"Known settings: {', '.join(sorted(_SCHEMA))}."
        )
    for key, value in raw.items():
        expected = _SCHEMA[key]
        if isinstance(value, bool) or not isinstance(value, expected):
            names = expected.__name__ if isinstance(expected, type) else "number"
            raise ConfigError(f"`{key}` in {where} should be a {names}, got {value!r}.")
    if "app" not in raw or not raw["app"].strip():
        raise ConfigError(
            f'`app` is missing in {where}. Point it at your application, e.g. app = "myapp:app".'
        )
    for key in ("pythonpath", "exclude", "ignore", "ignore_tables", "secrets"):
        if key in raw and not all(isinstance(item, str) for item in raw[key]):
            raise ConfigError(f"`{key}` in {where} should be a list of strings.")
    if "env" in raw and not all(isinstance(v, str) for v in raw["env"].values()):
        raise ConfigError(f"Every value in `env` ({where}) should be a string.")
    interface = raw.get("interface")
    if interface is not None and interface not in ("wsgi", "asgi"):
        raise ConfigError(f'`interface` in {where} must be "wsgi" or "asgi".')

    cfg = Config(root=root.resolve(), source=source, app=raw["app"].strip())
    for key, value in raw.items():
        if key != "app":
            setattr(cfg, key, value)
    cfg.timeout = float(cfg.timeout)
    return cfg


def validate_tape_name(name: str) -> str:
    if not TAPE_NAME_RE.match(name):
        raise ConfigError(
            f"{name!r} is not a usable tape name. Use letters, digits, '-', '_' or '.', "
            "starting with a letter or digit (e.g. `checkout` or `login-flow`)."
        )
    return name


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None
