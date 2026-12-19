"""Running ``unbroken check`` automatically when a coding agent finishes its turn.

For Claude Code this is a Stop hook: when the agent tries to finish and the API
behaves differently than the approved tapes, the hook exits with code 2 and
the report goes back to the agent, which then fixes the code or explains the
change. ``stop_hook_active`` is honoured so the hook never loops.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .config import Config

HOOK_MARKER = "unbroken check --hook"
_SKIP_DIRS = {
    ".git",
    ".hg",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "dist",
    "build",
    ".idea",
    ".vscode",
    ".claude",
}


def settings_path(root: Path, shared: bool) -> Path:
    return root / ".claude" / ("settings.json" if shared else "settings.local.json")


def hook_command(shared: bool) -> str:
    if shared:
        return HOOK_MARKER
    # A personal hook can point straight at this interpreter, so it works even when
    # the virtual environment isn't activated in the agent's shell.
    exe = sys.executable
    quoted = f'"{exe}"' if os.name == "nt" else shlex.quote(exe)
    return f"{quoted} -m {HOOK_MARKER}"


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    text = path.read_text("utf-8").strip()
    if not text:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not contain a JSON object")
    return data


def install(root: Path, *, shared: bool) -> tuple[Path, bool]:
    path = settings_path(root, shared)
    data = _load(path)
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault("Stop", [])
    for group in groups:
        for hook in group.get("hooks", []):
            if HOOK_MARKER in str(hook.get("command", "")):
                return path, False
    groups.append({"hooks": [{"type": "command", "command": hook_command(shared), "timeout": 600}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    return path, True


def uninstall(root: Path, *, shared: bool) -> tuple[Path, bool]:
    path = settings_path(root, shared)
    data = _load(path)
    groups = data.get("hooks", {}).get("Stop", [])
    changed = False
    kept_groups = []
    for group in groups:
        hooks = [h for h in group.get("hooks", []) if HOOK_MARKER not in str(h.get("command", ""))]
        changed |= len(hooks) != len(group.get("hooks", []))
        if hooks:
            kept_groups.append({**group, "hooks": hooks})
    if changed:
        if kept_groups:
            data["hooks"]["Stop"] = kept_groups
        else:
            data["hooks"].pop("Stop", None)
            if not data["hooks"]:
                data.pop("hooks")
        path.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    return path, changed


def read_hook_input() -> dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except OSError:
        return {}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def fingerprint(config: Config) -> str:
    """A cheap hash of the project's files, to skip checks when nothing has changed."""
    skip_files: set[Path] = set()
    if config.database and config.database.startswith("sqlite"):
        from .state import sqlite_path

        try:
            db = sqlite_path(config.database, config.root).resolve()
            skip_files = {Path(str(db) + s) for s in ("", "-wal", "-shm", "-journal")}
        except Exception:
            pass
    data_dir = config.data_dir
    digest = hashlib.sha256()
    count = 0
    for dirpath, dirnames, filenames in os.walk(config.root):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in _SKIP_DIRS and (current / d).resolve() != data_dir
        )
        for name in sorted(filenames):
            path = current / name
            if path.resolve() in skip_files or name.endswith((".pyc", ".log")):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            digest.update(
                f"{path.relative_to(config.root)}|{stat.st_size}|{stat.st_mtime_ns}\n".encode()
            )
            count += 1
            if count > 50_000:
                break
    tapes = config.tapes_dir
    if tapes.is_dir():
        for tape in sorted(tapes.glob("*.json")):
            stat = tape.stat()
            digest.update(f"tape:{tape.name}|{stat.st_size}|{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def cache_path(config: Config) -> Path:
    return config.tmp_dir / "hook-last-pass.json"


def unchanged_since_last_pass(config: Config, current: str) -> bool:
    try:
        return json.loads(cache_path(config).read_text("utf-8")).get("fingerprint") == current
    except (OSError, ValueError):
        return False


def remember_pass(config: Config, current: str) -> None:
    path = cache_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fingerprint": current}), "utf-8")
