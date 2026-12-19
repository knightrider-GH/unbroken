import json
import sqlite3
from pathlib import Path

from unbroken.state import Database, SqliteSwap, diff_snapshots, recover_interrupted


def make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, avatar BLOB);
        CREATE TABLE tags (label TEXT);
        INSERT INTO users (name, avatar) VALUES ('ved', x'00ff');
        INSERT INTO tags VALUES ('a');
        PRAGMA user_version = 7;
        """
    )
    conn.commit()
    conn.close()


def test_snapshot_and_diff(tmp_path):
    path = tmp_path / "app.db"
    make_db(path)
    db = Database.from_url(f"sqlite:///{path}", tmp_path)
    before = db.snapshot([], 1000)
    assert before["users"].key_columns == ["id"]
    assert before["tags"].key_columns == ["rowid"]
    assert next(iter(before["users"].rows.values()))["avatar"] == "base64:AP8="

    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO users (name) VALUES ('asha')")
    conn.execute("UPDATE users SET name = 'Ved' WHERE id = 1")
    conn.execute("DELETE FROM tags")
    conn.commit()
    conn.close()

    effects = diff_snapshots(before, db.snapshot([], 1000))
    assert effects["users"]["added"] == [{"id": 2, "name": "asha", "avatar": None}]
    assert effects["users"]["changed"] == [
        {"key": {"id": 1}, "before": {"name": "ved"}, "after": {"name": "Ved"}}
    ]
    assert effects["tags"]["removed"] == [{"label": "a"}]


def test_ignored_and_oversized_tables(tmp_path):
    path = tmp_path / "app.db"
    make_db(path)
    db = Database.from_url("sqlite:///app.db", tmp_path)
    snap = db.snapshot(["tags"], 0)
    assert "tags" not in snap
    assert snap["users"].skipped


def test_relative_paths_resolve_from_the_project(tmp_path):
    db = Database.from_url("sqlite:///instance/app.db", tmp_path)
    assert db.path == tmp_path / "instance" / "app.db"


def test_seed_round_trip_keeps_sequences_and_user_version(tmp_path):
    path = tmp_path / "app.db"
    make_db(path)
    db = Database.from_url("sqlite:///app.db", tmp_path)
    seed = tmp_path / "seed.sql"
    assert db.dump_seed(seed) is True

    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO users (name) VALUES ('temp')")
    conn.execute("DELETE FROM users WHERE name = 'temp'")
    conn.commit()
    conn.close()

    db.load_seed(seed, existed=True)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    conn.execute("INSERT INTO users (name) VALUES ('next')")
    assert conn.execute("SELECT max(id) FROM users").fetchone()[0] == 2
    conn.close()


def test_seed_of_missing_database_deletes_it_on_load(tmp_path):
    db = Database.from_url("sqlite:///app.db", tmp_path)
    seed = tmp_path / "seed.sql"
    assert db.dump_seed(seed) is False
    make_db(tmp_path / "app.db")
    db.load_seed(seed, existed=False)
    assert not (tmp_path / "app.db").exists()


def test_swap_always_restores(tmp_path):
    path = tmp_path / "app.db"
    make_db(path)
    db = Database.from_url("sqlite:///app.db", tmp_path)
    seed = tmp_path / "seed.sql"
    empty = Database.from_url("sqlite:///empty.db", tmp_path)
    conn = sqlite3.connect(tmp_path / "empty.db")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, avatar BLOB)")
    conn.commit()
    conn.close()
    empty.dump_seed(seed)
    try:
        with SqliteSwap(db, tmp_path / "tmp") as swap:
            swap.load(seed, True)
            assert sqlite3.connect(path).execute("SELECT count(*) FROM users").fetchone()[0] == 0
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert sqlite3.connect(path).execute("SELECT name FROM users").fetchall() == [("ved",)]
    assert not (tmp_path / "tmp" / "db-backup.json").exists()


def test_interrupted_swap_is_repaired(tmp_path):
    path = tmp_path / "app.db"
    make_db(path)
    db = Database.from_url("sqlite:///app.db", tmp_path)
    swap = SqliteSwap(db, tmp_path / "tmp")
    swap.__enter__()  # simulate a crash: never exits
    db.delete_files()
    message = recover_interrupted(tmp_path / "tmp")
    assert message and "Restored" in message
    assert sqlite3.connect(path).execute("SELECT name FROM users").fetchall() == [("ved",)]
    assert recover_interrupted(tmp_path / "tmp") is None


def test_marker_is_valid_json(tmp_path):
    path = tmp_path / "app.db"
    make_db(path)
    db = Database.from_url("sqlite:///app.db", tmp_path)
    with SqliteSwap(db, tmp_path / "tmp"):
        info = json.loads((tmp_path / "tmp" / "db-backup.json").read_text())
        assert info["existed"] is True
