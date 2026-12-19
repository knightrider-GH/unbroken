"""``unbroken init``: find the app and the database, and write the settings."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".env",
    "virtualenv",
    "node_modules",
    "__pycache__",
    ".unbroken",
    "build",
    "dist",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "site-packages",
    ".idea",
    ".vscode",
    "migrations",
    "tests",
    "test",
    "docs",
    ".eggs",
}

_APP_RE = re.compile(
    r"^(?P<name>[A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*(?P<kind>Flask|FastAPI|Starlette|Quart|Litestar|Sanic)\(",
    re.M,
)
_FACTORY_RE = re.compile(
    r"^(?:async\s+)?def\s+(?P<name>create_app|make_app|app_factory|get_app)\s*\(", re.M
)
_DJANGO_RE = re.compile(r"^application\s*=\s*get_(?P<kind>wsgi|asgi)_application\(", re.M)
_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


@dataclass
class AppCandidate:
    spec: str
    framework: str
    file: Path
    pythonpath: str | None = None

    @property
    def score(self) -> tuple[int, int, str]:
        preferred = {
            "app.py": 0,
            "main.py": 0,
            "wsgi.py": 1,
            "asgi.py": 1,
            "__init__.py": 1,
            "server.py": 1,
            "api.py": 1,
        }
        return (preferred.get(self.file.name, 2), len(self.file.parts), self.spec)


def _walk(root: Path, max_depth: int = 4) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".") and depth < max_depth
        )
        for name in sorted(filenames):
            found.append(Path(dirpath) / name)
    return found


def _module_for(path: Path, root: Path) -> tuple[str, str | None]:
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    pythonpath = None
    if parts and parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
        pythonpath = "src"
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts), pythonpath


def find_apps(root: Path) -> list[AppCandidate]:
    candidates: list[AppCandidate] = []
    for path in _walk(root):
        if path.suffix != ".py":
            continue
        try:
            text = path.read_text("utf-8", errors="ignore")
        except OSError:
            continue
        if not any(
            word in text
            for word in (
                "Flask(",
                "FastAPI(",
                "Starlette(",
                "Quart(",
                "Litestar(",
                "Sanic(",
                "get_wsgi_application",
                "get_asgi_application",
                "def create_app",
                "def make_app",
                "def app_factory",
                "def get_app",
            )
        ):
            continue
        module, pythonpath = _module_for(path, root)
        if not module:
            continue
        for m in _APP_RE.finditer(text):
            candidates.append(
                AppCandidate(f"{module}:{m.group('name')}", m.group("kind"), path, pythonpath)
            )
        has_instance = any(c.file == path for c in candidates)
        for m in _FACTORY_RE.finditer(text):
            if not has_instance:
                candidates.append(
                    AppCandidate(f"{module}:{m.group('name')}()", "factory", path, pythonpath)
                )
        for m in _DJANGO_RE.finditer(text):
            candidates.append(
                AppCandidate(
                    f"{module}:application", f"Django ({m.group('kind').upper()})", path, pythonpath
                )
            )
    unique = {c.spec: c for c in candidates}
    return sorted(unique.values(), key=lambda c: c.score)


def find_sqlite_files(root: Path) -> list[Path]:
    files = [p for p in _walk(root, max_depth=3) if p.suffix in _DB_SUFFIXES and p.is_file()]
    real = []
    for p in files:
        try:
            with p.open("rb") as fh:
                if fh.read(16) == b"SQLite format 3\x00":
                    real.append(p)
        except OSError:
            continue
    return sorted(real, key=lambda p: (-p.stat().st_mtime, str(p)))


def sqlite_url(path: Path, root: Path) -> str:
    try:
        rel = path.relative_to(root)
        return "sqlite:///" + rel.as_posix()
    except ValueError:
        return "sqlite:///" + path.as_posix()


def render_settings(app: str, database: str | None, pythonpath: str | None, *, table: bool) -> str:
    lines = ["[tool.unbroken]"] if table else []
    lines.append(f'app = "{app}"')
    if pythonpath:
        lines.append(f'pythonpath = ["{pythonpath}"]')
    if database:
        lines.append(f'database = "{database}"')
    else:
        lines.append(
            '# database = "sqlite:///dev.db"   # watch what each request writes to the database'
        )
    lines.append(
        '# reset = "myapp.testing:reset_db"  # for PostgreSQL/MySQL: put the database in a known state'
    )
    lines.append('# ignore = ["body.request_id"]      # values that are allowed to change')
    return "\n".join(lines) + "\n"


def write_settings(root: Path, text_with_table: str, text_plain: str) -> Path:
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        current = pyproject.read_text("utf-8")
        sep = "" if current.endswith("\n\n") else "\n" if current.endswith("\n") else "\n\n"
        pyproject.write_text(current + sep + text_with_table, "utf-8")
        return pyproject
    target = root / "unbroken.toml"
    target.write_text(text_plain, "utf-8")
    return target


def ensure_gitignore(root: Path, data_dir: str) -> bool:
    entry = f"{data_dir.rstrip('/')}/tmp/"
    path = root / ".gitignore"
    if path.is_file():
        text = path.read_text("utf-8")
        if entry in text.split():
            return False
        sep = "" if text.endswith("\n") or not text else "\n"
        path.write_text(text + sep + f"{entry}\n", "utf-8")
        return True
    path.write_text(f"{entry}\n", "utf-8")
    return True
