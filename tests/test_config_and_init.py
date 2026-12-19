import json

import pytest

from unbroken.config import ConfigError, load_config, parse_config, validate_tape_name
from unbroken.hooks import fingerprint, install, uninstall
from unbroken.init import (
    ensure_gitignore,
    find_apps,
    find_sqlite_files,
    render_settings,
    write_settings,
)


def test_settings_from_pyproject_found_from_a_subfolder(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.unbroken]\napp = "app:app"\n')
    (tmp_path / "pkg").mkdir()
    config = load_config(tmp_path / "pkg")
    assert config.root == tmp_path.resolve()
    assert config.app == "app:app"


def test_standalone_file(tmp_path):
    (tmp_path / "unbroken.toml").write_text('app = "main:app"\ntimeout = 30\n')
    config = load_config(tmp_path)
    assert config.timeout == 30.0


def test_helpful_errors(tmp_path):
    with pytest.raises(ConfigError, match="unbroken init"):
        load_config(tmp_path)
    with pytest.raises(ConfigError, match="Unknown setting"):
        parse_config(
            {"app": "a:b", "databse": "x"}, root=tmp_path, source=tmp_path / "unbroken.toml"
        )
    with pytest.raises(ConfigError, match="should be a list"):
        parse_config(
            {"app": "a:b", "ignore": "body.x"}, root=tmp_path, source=tmp_path / "unbroken.toml"
        )
    with pytest.raises(ConfigError, match="missing"):
        parse_config({}, root=tmp_path, source=tmp_path / "unbroken.toml")


def test_tape_names():
    assert validate_tape_name("login-flow_2") == "login-flow_2"
    for bad in ("", "../x", "a b", "-x"):
        with pytest.raises(ConfigError):
            validate_tape_name(bad)


def test_find_apps(tmp_path):
    (tmp_path / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    (tmp_path / "src" / "shop").mkdir(parents=True)
    (tmp_path / "src" / "shop" / "main.py").write_text(
        "from fastapi import FastAPI\napi: FastAPI = FastAPI()\n"
    )
    (tmp_path / "factory").mkdir()
    (tmp_path / "factory" / "__init__.py").write_text("def create_app():\n    pass\n")
    (tmp_path / "site" / "site").mkdir(parents=True)
    (tmp_path / "site" / "site" / "wsgi.py").write_text("application = get_wsgi_application()\n")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "lib.py").write_text("app = Flask(__name__)\n")
    specs = {c.spec: c for c in find_apps(tmp_path)}
    assert set(specs) == {
        "app:app",
        "shop.main:api",
        "factory:create_app()",
        "site.site.wsgi:application",
    }
    assert specs["shop.main:api"].pythonpath == "src"
    assert find_apps(tmp_path)[0].spec == "app:app"


def test_find_sqlite_files_checks_the_header(tmp_path):
    import sqlite3

    sqlite3.connect(tmp_path / "real.db").execute("CREATE TABLE t (x)").connection.commit()
    (tmp_path / "fake.db").write_text("not a database")
    assert [p.name for p in find_sqlite_files(tmp_path)] == ["real.db"]


def test_write_settings_appends_to_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    path = write_settings(tmp_path, render_settings("app:app", None, None, table=True), "")
    assert path.name == "pyproject.toml"
    assert load_config(tmp_path).app == "app:app"


def test_write_settings_creates_unbroken_toml(tmp_path):
    path = write_settings(
        tmp_path, "", render_settings("app:app", "sqlite:///x.db", "src", table=False)
    )
    assert path.name == "unbroken.toml"
    config = load_config(tmp_path)
    assert config.database == "sqlite:///x.db" and config.pythonpath == ["src"]


def test_gitignore(tmp_path):
    assert ensure_gitignore(tmp_path, ".unbroken") is True
    assert ensure_gitignore(tmp_path, ".unbroken") is False
    assert (tmp_path / ".gitignore").read_text() == ".unbroken/tmp/\n"


def test_hook_install_merges_and_uninstalls(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Bash(ls)"]},
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
            }
        )
    )
    path, changed = install(tmp_path, shared=True)
    assert changed and path == settings
    assert install(tmp_path, shared=True)[1] is False
    data = json.loads(settings.read_text())
    assert data["permissions"] == {"allow": ["Bash(ls)"]}
    commands = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
    assert commands == ["echo hi", "unbroken check --hook"]
    assert uninstall(tmp_path, shared=True)[1] is True
    data = json.loads(settings.read_text())
    assert [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]] == ["echo hi"]


def test_personal_hook_uses_this_python(tmp_path):
    import sys

    path, _ = install(tmp_path, shared=False)
    command = json.loads(path.read_text())["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert path.name == "settings.local.json"
    assert sys.executable in command and command.endswith("-m unbroken check --hook")


def test_fingerprint_changes_with_code_but_not_with_the_database(tmp_path):
    (tmp_path / "unbroken.toml").write_text('app = "app:app"\ndatabase = "sqlite:///app.db"\n')
    (tmp_path / "app.py").write_text("x = 1\n")
    (tmp_path / "app.db").write_text("1")
    config = load_config(tmp_path)
    first = fingerprint(config)
    (tmp_path / "app.db").write_text("22")
    assert fingerprint(config) == first
    (tmp_path / "app.py").write_text("x = 2  # edited\n")
    assert fingerprint(config) != first
