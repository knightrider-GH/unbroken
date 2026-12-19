"""Reading the database before and after each request, and putting it back afterwards.

Two readers:

* SQLite files, through the standard library. These also get automatic
  "seed" handling: the file is dumped when a tape is recorded and restored
  before every replay, so replays start from the same data.
* Anything SQLAlchemy can open (PostgreSQL, MySQL, ...). These need a
  ``reset`` hook to start from a known state.

Effects are stored per table as rows added, removed and changed, keyed by
primary key. Only small, development-sized databases are read in full; tables
larger than ``max_rows`` are skipped with a warning.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as _dt
import decimal
import json
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ConfigError

Row = dict[str, Any]


@dataclass
class TableState:
    key_columns: list[str]
    rows: dict[str, Row] = field(default_factory=dict)
    skipped: bool = False
    row_count: int = 0


Snapshot = dict[str, TableState]


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "base64:" + base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    return str(value)


class Database:
    kind = "base"

    def __init__(self, url: str) -> None:
        self.url = url
        self.warned: set[str] = set()

    @staticmethod
    def from_url(url: str, root: Path) -> Database:
        if url.startswith("sqlite"):
            return SqliteDatabase(url, sqlite_path(url, root))
        return SqlAlchemyDatabase(url)

    def snapshot(self, ignore_tables: list[str], max_rows: int) -> Snapshot:
        raise NotImplementedError

    def describe(self) -> str:
        return self.url


def sqlite_path(url: str, root: Path) -> Path:
    if url.startswith("sqlite:///"):
        rest = url[len("sqlite:///") :]
    elif url.startswith("sqlite://"):
        rest = url[len("sqlite://") :]
    else:
        rest = url
    rest = rest.split("?", 1)[0]
    if rest in ("", ":memory:") or rest.startswith("file::memory:"):
        raise ConfigError(
            "An in-memory SQLite database can't be watched from outside the app. "
            "Use a file database for development (e.g. sqlite:///dev.db)."
        )
    path = Path(rest)
    return path if path.is_absolute() else (root / path)


class SqliteDatabase(Database):
    kind = "sqlite"

    def __init__(self, url: str, path: Path) -> None:
        super().__init__(url)
        self.path = path

    def describe(self) -> str:
        return str(self.path)

    def exists(self) -> bool:
        return self.path.is_file()

    @contextlib.contextmanager
    def _connect_ro(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            yield conn
        finally:
            conn.close()

    def snapshot(self, ignore_tables: list[str], max_rows: int) -> Snapshot:
        if not self.exists():
            return {}
        result: Snapshot = {}
        with self._connect_ro() as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            for table in tables:
                if table in ignore_tables:
                    continue
                quoted = _quote(table)
                info = conn.execute(f"PRAGMA table_info({quoted})").fetchall()
                pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
                count = conn.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                if count > max_rows:
                    result[table] = TableState(pk or ["rowid"], skipped=True, row_count=count)
                    continue
                state = TableState(pk or ["rowid"], row_count=count)
                if pk:
                    cursor = conn.execute(f"SELECT * FROM {quoted}")
                    cols = [d[0] for d in cursor.description]
                    for values in cursor:
                        row = {c: jsonable(v) for c, v in zip(cols, values)}
                        state.rows[_key(row, pk)] = row
                else:
                    try:
                        cursor = conn.execute(f"SELECT rowid AS __unbroken_rowid, * FROM {quoted}")
                    except sqlite3.OperationalError:
                        cursor = None
                    if cursor is None:
                        _add_keyless(state, conn.execute(f"SELECT * FROM {quoted}"))
                    else:
                        cols = [d[0] for d in cursor.description]
                        for values in cursor:
                            row = {c: jsonable(v) for c, v in zip(cols, values)}
                            rowid = row.pop("__unbroken_rowid")
                            state.rows[json.dumps([rowid])] = row
                result[table] = state
        return result

    # -- seeds ---------------------------------------------------------------

    def dump_seed(self, dest: Path) -> bool:
        """Write the current contents as SQL. Returns False if the file doesn't exist yet."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not self.exists():
            dest.write_text(
                "-- unbroken: the database file did not exist when this tape was recorded\n",
                "utf-8",
            )
            return False
        src = sqlite3.connect(str(self.path), timeout=30)
        try:
            user_version = src.execute("PRAGMA user_version").fetchone()[0]
            with dest.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write("-- unbroken seed for " + self.path.name + "\n")
                for line in src.iterdump():
                    fh.write(line + "\n")
                if user_version:
                    fh.write(f"PRAGMA user_version={int(user_version)};\n")
        finally:
            src.close()
        return True

    def load_seed(self, seed: Path, existed: bool) -> None:
        if not existed:
            self.delete_files()
            return
        script = seed.read_text("utf-8")
        mem = sqlite3.connect(":memory:")
        try:
            mem.executescript(script)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            dst = sqlite3.connect(str(self.path), timeout=30)
            try:
                mem.backup(dst)
            finally:
                dst.close()
        finally:
            mem.close()

    def backup_to(self, dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        if not self.exists():
            return False
        src = sqlite3.connect(str(self.path), timeout=30)
        try:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return True

    def restore_from(self, backup: Path, existed: bool) -> None:
        if not existed:
            self.delete_files()
            return
        src = sqlite3.connect(str(backup))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            dst = sqlite3.connect(str(self.path), timeout=30)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

    def delete_files(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            _remove_with_retry(Path(str(self.path) + suffix))


class SqlAlchemyDatabase(Database):
    kind = "sqlalchemy"

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self._engine: Any = None

    def _get_engine(self) -> Any:
        if self._engine is None:
            try:
                import sqlalchemy
            except ImportError:
                raise ConfigError(
                    f"Reading {self.url.split(':', 1)[0]} databases needs SQLAlchemy and a driver.\n"
                    "Install them with: pip install 'unbroken[sql]' (plus your driver, e.g. psycopg or pymysql)."
                ) from None
            try:
                self._engine = sqlalchemy.create_engine(
                    self.url, poolclass=sqlalchemy.pool.NullPool
                )
            except Exception as exc:
                raise ConfigError(f"Could not open database {self.url!r}: {exc}") from None
        return self._engine

    def describe(self) -> str:
        url = self.url
        if "@" in url:  # hide credentials
            scheme, _, rest = url.partition("://")
            url = f"{scheme}://***@{rest.split('@', 1)[1]}"
        return url

    def snapshot(self, ignore_tables: list[str], max_rows: int) -> Snapshot:
        import sqlalchemy

        engine = self._get_engine()
        result: Snapshot = {}
        inspector = sqlalchemy.inspect(engine)
        quote = engine.dialect.identifier_preparer.quote
        with engine.connect() as conn:
            for table in sorted(inspector.get_table_names()):
                if table in ignore_tables:
                    continue
                pk = list(inspector.get_pk_constraint(table).get("constrained_columns") or [])
                q = quote(table)
                count = conn.execute(sqlalchemy.text(f"SELECT count(*) FROM {q}")).scalar() or 0
                if count > max_rows:
                    result[table] = TableState(pk or ["*"], skipped=True, row_count=count)
                    continue
                state = TableState(pk or ["*"], row_count=count)
                cursor = conn.execute(sqlalchemy.text(f"SELECT * FROM {q}"))
                cols = list(cursor.keys())
                if pk:
                    for values in cursor:
                        row = {c: jsonable(v) for c, v in zip(cols, values)}
                        state.rows[_key(row, pk)] = row
                else:
                    _add_keyless(state, cursor, cols)
                result[table] = state
        return result


def _remove_with_retry(path: Path, attempts: int = 40) -> None:
    """Delete a file, waiting a little if Windows still has it locked.

    A process that just exited, or a virus scanner, can hold a file for a moment
    after the program that opened it is gone.
    """
    for attempt in range(attempts):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if os.name != "nt" or attempt == attempts - 1:
                raise PermissionError(
                    f"{path} is in use by another program, so it can't be reset for the replay. "
                    "Stop anything that has the database open (your dev server, a database viewer) "
                    "and try again."
                ) from None
            time.sleep(0.05 * (attempt + 1) if attempt < 10 else 0.5)


def _add_keyless(state: TableState, cursor: Any, cols: list[str] | None = None) -> None:
    state.key_columns = ["*"]
    if cols is None:
        cols = [d[0] for d in cursor.description]
    seen: dict[str, int] = {}
    for values in cursor:
        row = {c: jsonable(v) for c, v in zip(cols, values)}
        base = json.dumps(row, sort_keys=True)
        n = seen.get(base, 0)
        seen[base] = n + 1
        state.rows[f"{base}#{n}"] = row


def _key(row: Row, pk: list[str]) -> str:
    return json.dumps([row.get(c) for c in pk], default=str)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sort_key(key: str) -> tuple[int, Any]:
    """Numeric primary keys sort numerically; everything else as text."""
    if key.startswith("["):
        try:
            parts = json.loads(key)
        except ValueError:
            return (2, key)
        if parts and all(isinstance(p, (int, float)) and not isinstance(p, bool) for p in parts):
            return (0, parts)
        return (1, key)
    return (2, key)


def diff_snapshots(before: Snapshot, after: Snapshot) -> dict[str, Any]:
    """Rows added, removed and changed between two snapshots, per table."""
    effects: dict[str, Any] = {}
    for table in sorted(set(before) | set(after)):
        b = before.get(table)
        a = after.get(table)
        if (b and b.skipped) or (a and a.skipped):
            continue
        b_rows = b.rows if b else {}
        a_rows = a.rows if a else {}
        present = a or b
        key_cols = present.key_columns if present is not None else []
        added = [a_rows[k] for k in sorted(set(a_rows) - set(b_rows), key=_sort_key)]
        removed = [b_rows[k] for k in sorted(set(b_rows) - set(a_rows), key=_sort_key)]
        changed = []
        for k in sorted(set(a_rows) & set(b_rows), key=_sort_key):
            old, new = b_rows[k], a_rows[k]
            if old != new:
                cols = [c for c in dict.fromkeys([*old, *new]) if old.get(c) != new.get(c)]
                entry: dict[str, Any] = {}
                if key_cols and key_cols not in (["*"], ["rowid"]):
                    entry["key"] = {c: new.get(c, old.get(c)) for c in key_cols}
                else:
                    entry["key"] = {"rowid": json.loads(k)[0]} if key_cols == ["rowid"] else {}
                entry["before"] = {c: old.get(c) for c in cols}
                entry["after"] = {c: new.get(c) for c in cols}
                changed.append(entry)
        table_effect: dict[str, Any] = {}
        if b is None and a is not None:
            table_effect["created"] = True
        if a is None and b is not None:
            table_effect["dropped"] = True
        if added:
            table_effect["added"] = added
        if removed:
            table_effect["removed"] = removed
        if changed:
            table_effect["changed"] = changed
        if table_effect:
            effects[table] = table_effect
    return effects


def skipped_tables(snapshot: Snapshot) -> list[tuple[str, int]]:
    return [(name, t.row_count) for name, t in snapshot.items() if t.skipped]


def summarize_effects(effects: dict[str, Any] | None) -> str:
    if not effects:
        return ""
    parts = []
    for table, eff in effects.items():
        bits = []
        if eff.get("added"):
            bits.append(f"+{len(eff['added'])}")
        if eff.get("changed"):
            bits.append(f"~{len(eff['changed'])}")
        if eff.get("removed"):
            bits.append(f"-{len(eff['removed'])}")
        if eff.get("created"):
            bits.append("created")
        if eff.get("dropped"):
            bits.append("dropped")
        parts.append(f"{table} {' '.join(bits)}")
    return ", ".join(parts)


# ---------------------------------------------------------------- swap guard


class SqliteSwap:
    """Temporarily replace a SQLite file with a tape's seed, and always put it back.

    A marker file records the backup so an interrupted run (power cut, kill -9)
    is repaired the next time unbroken starts.
    """

    def __init__(self, db: SqliteDatabase, tmp_dir: Path) -> None:
        self.db = db
        self.tmp_dir = tmp_dir
        self.backup = tmp_dir / "db-backup.sqlite"
        self.marker = tmp_dir / "db-backup.json"
        self.existed = False
        self.active = False

    def __enter__(self) -> SqliteSwap:
        recover_interrupted(self.tmp_dir)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.existed = self.db.backup_to(self.backup)
        self.marker.write_text(
            json.dumps(
                {"path": str(self.db.path), "existed": self.existed, "backup": str(self.backup)}
            ),
            "utf-8",
        )
        self.active = True
        return self

    def load(self, seed: Path, existed: bool) -> None:
        self.db.load_seed(seed, existed)

    def __exit__(self, *exc: object) -> None:
        if self.active:
            self.db.restore_from(self.backup, self.existed)
            with contextlib.suppress(FileNotFoundError):
                self.backup.unlink()
            with contextlib.suppress(FileNotFoundError):
                self.marker.unlink()
            self.active = False


def recover_interrupted(tmp_dir: Path) -> str | None:
    """Undo a swap left behind by a crashed run. Returns a message if anything was restored."""
    marker = tmp_dir / "db-backup.json"
    if not marker.is_file():
        return None
    try:
        info = json.loads(marker.read_text("utf-8"))
        db = SqliteDatabase("sqlite:///" + info["path"], Path(info["path"]))
        backup = Path(info["backup"])
        if info.get("existed"):
            if not backup.is_file():
                raise FileNotFoundError(backup)
            db.restore_from(backup, True)
        else:
            db.delete_files()
        backup.unlink(missing_ok=True)
        marker.unlink()
        return f"Restored {info['path']} from a previous run that was interrupted."
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        stash = tmp_dir / "db-backup.kept"
        with contextlib.suppress(OSError):
            shutil.move(str(marker), str(stash))
        return f"Found a backup from an interrupted run but could not restore it ({exc}). It is kept at {stash}."
