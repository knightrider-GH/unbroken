"""Running replay workers from the parent process.

The parent owns everything that must survive the app misbehaving: putting
the SQLite seed in place, the timeout, and restoring the database afterwards.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, ConfigError
from .state import Database, SqliteDatabase, SqliteSwap, recover_interrupted
from .tape import Tape


@dataclass
class RunResult:
    exchanges: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    failed_at: int | None = None
    log: Path | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None


class ReplayFailed(Exception):
    def __init__(self, message: str, log: Path | None = None) -> None:
        super().__init__(message)
        self.log = log


LOCK_WAIT_SECONDS = 300.0


@contextlib.contextmanager
def project_lock(config: Config) -> Iterator[None]:
    """Only one unbroken process may replay in a project at a time (they share the database)."""
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    lock = config.tmp_dir / "replay.lock"
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    told = False
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _stale(lock):
                with contextlib.suppress(FileNotFoundError):
                    lock.unlink()
                continue
            if time.monotonic() > deadline:
                raise ConfigError(
                    f"Another unbroken run has been replaying in this project for a while ({lock}). "
                    "If nothing else is running, delete that file and try again."
                ) from None
            if not told:
                print(
                    "Waiting for another unbroken run in this project to finish…", file=sys.stderr
                )
                told = True
            time.sleep(0.25)
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(str(os.getpid()))
        break
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()


def _stale(lock: Path) -> bool:
    try:
        pid = int(lock.read_text().strip() or 0)
        age = time.time() - lock.stat().st_mtime
    except (OSError, ValueError):
        return False
    if os.name != "nt" and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False
    return age > 3600


def recovered_message(config: Config) -> str | None:
    return recover_interrupted(config.tmp_dir)


def _job(
    config: Config, tape: Tape | None, mode: str, exchanges: list[dict[str, Any]], progress: Path
) -> dict[str, Any]:
    return {
        "mode": mode,
        "root": str(config.root),
        "app": config.app,
        "interface": config.interface,
        "pythonpath": config.python_paths(),
        "env": config.resolved_env(),
        "reset": config.reset,
        "database": config.database,
        "ignore_tables": config.ignore_tables,
        "max_rows": config.max_rows,
        "max_body": config.max_body,
        "secret_names": list(config.secrets),
        "exchanges": exchanges,
        "progress": str(progress),
    }


def _spawn(config: Config, job: dict[str, Any], label: str) -> tuple[dict[str, Any], Path]:
    tmp = config.tmp_dir
    tmp.mkdir(parents=True, exist_ok=True)
    job_path = tmp / f"job-{label}.json"
    result_path = tmp / f"result-{label}.json"
    log_path = tmp / f"replay-{label}.log"
    progress = Path(job["progress"])
    for p in (result_path, progress):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()
    job_path.write_text(json.dumps(job, ensure_ascii=False), "utf-8")

    env = os.environ.copy()
    env.update(config.resolved_env())
    paths = [*config.python_paths(), *filter(None, [env.get("PYTHONPATH")])]
    # From a plain source checkout, make sure the worker imports this copy of unbroken.
    # (Never put site-packages on PYTHONPATH: it would sit in front of the standard library.)
    pkg_parent = Path(__file__).resolve().parent.parent
    if pkg_parent.name not in ("site-packages", "dist-packages"):
        paths.insert(0, str(pkg_parent))
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env.setdefault("PYTHONUNBUFFERED", "1")
    cmd = [sys.executable, "-m", "unbroken.worker", str(job_path), str(result_path)]
    with log_path.open("wb") as log:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(config.root),
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=config.timeout,
            )
        except subprocess.TimeoutExpired:
            where = _read_progress(progress)
            at = f" while replaying request #{where + 1}" if where is not None else ""
            raise ReplayFailed(
                f"The replay took longer than {config.timeout:.0f}s{at} and was stopped. "
                "If the app waits on something external, point it elsewhere with [tool.unbroken.env], "
                "or raise `timeout` in the settings.",
                log_path,
            ) from None
    with contextlib.suppress(FileNotFoundError):
        job_path.unlink()
    if not result_path.is_file():
        raise ReplayFailed(
            f"The replay process exited (code {proc.returncode}) before reporting back. "
            "The app may have called os._exit() or crashed the interpreter.",
            log_path,
        )
    result = json.loads(result_path.read_text("utf-8"))
    result_path.unlink()
    with contextlib.suppress(FileNotFoundError):
        progress.unlink()
    return result, log_path


def _read_progress(path: Path) -> int | None:
    try:
        return int(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def prepared_state(config: Config, tape: Tape) -> Iterator[SqliteSwap | None]:
    """Yield a swap guard when the tape carries a SQLite seed, else None."""
    if tape.state.get("kind") != "sqlite" or not config.database:
        yield None
        return
    db = Database.from_url(config.database, config.root)
    if not isinstance(db, SqliteDatabase):
        yield None
        return
    with SqliteSwap(db, config.tmp_dir) as swap:
        yield swap


def replay(config: Config, tape: Tape, *, runs: int = 1, min_gap: float = 0.0) -> list[RunResult]:
    """Replay a tape ``runs`` times, each in a fresh process from the same starting data."""
    if tape.state.get("kind") == "sqlite" and not config.database:
        raise ConfigError(
            f"Tape {tape.name!r} was recorded with a SQLite seed, but `database` is no longer set."
        )
    seed = config.seeds_dir / f"{tape.name}.sql"
    if tape.state.get("kind") == "sqlite" and not seed.is_file():
        raise ConfigError(
            f"The seed for tape {tape.name!r} is missing ({seed}). Record the tape again."
        )
    results: list[RunResult] = []
    with project_lock(config), prepared_state(config, tape) as swap:
        last_start = 0.0
        for i in range(runs):
            wait = min_gap - (time.monotonic() - last_start)
            if i and wait > 0:
                time.sleep(wait)
            last_start = time.monotonic()
            if swap is not None:
                swap.load(seed, bool(tape.state.get("existed", True)))
            progress = config.tmp_dir / f"progress-{tape.name}.txt"
            job = _job(config, tape, "replay", tape.exchanges, progress)
            try:
                data, log = _spawn(config, job, f"{tape.name}-{i}")
            except ReplayFailed as exc:
                results.append(RunResult(error=str(exc), log=exc.log))
                break
            if not data.get("ok"):
                results.append(
                    RunResult(
                        error=data.get("error") or "unknown error",
                        failed_at=data.get("last_index"),
                        log=log,
                    )
                )
                break
            results.append(
                RunResult(
                    exchanges=data.get("exchanges", []),
                    log=log,
                    extra={"interface": data.get("interface")},
                )
            )
    return results


def migrate_seed(config: Config, tape: Tape, command: str) -> tuple[int, str]:
    """Run ``command`` against a tape's saved SQLite database and save the result as the new seed."""
    seed = config.seeds_dir / f"{tape.name}.sql"
    if tape.state.get("kind") != "sqlite" or not config.database or not seed.is_file():
        return -1, "no SQLite seed"
    db = Database.from_url(config.database, config.root)
    if not isinstance(db, SqliteDatabase):
        return -1, "no SQLite seed"
    if not tape.state.get("existed", True):
        return -1, "the database didn't exist when it was recorded (the app creates it)"
    env = os.environ.copy()
    env.update(config.resolved_env())
    with project_lock(config), SqliteSwap(db, config.tmp_dir) as swap:
        swap.load(seed, bool(tape.state.get("existed", True)))
        proc = subprocess.run(
            command, shell=True, cwd=str(config.root), env=env, capture_output=True, text=True
        )
        if proc.returncode != 0:
            return proc.returncode, (proc.stdout + proc.stderr).strip()
        existed = db.dump_seed(seed)
    tape.state["existed"] = existed
    return 0, ""


def routes(config: Config, requests: list[dict[str, Any]]) -> dict[str, Any]:
    progress = config.tmp_dir / "progress-routes.txt"
    job = _job(config, None, "routes", [{"request": r} for r in requests], progress)
    with project_lock(config):
        data, log = _spawn(config, job, "routes")
    if not data.get("ok"):
        raise ReplayFailed(data.get("error") or "unknown error", log)
    return data
