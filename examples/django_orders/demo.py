"""Record once and check two regressions in disposable copies of the example."""

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter

HERE = Path(__file__).resolve().parent


@contextmanager
def sandbox(postgres):
    env = dict(os.environ)
    env.pop("ORDERS_DEMO_DB", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    env["NO_PROXY"] = "127.0.0.1,localhost"
    if not postgres:
        yield env, "sqlite:///orders.db"
        return

    # libpq can use PGHOSTADDR in preference to the host in a connection URL.
    if os.environ.get("PGHOSTADDR") or os.environ.get("PGSERVICE"):
        raise ValueError("Unset PGHOSTADDR and PGSERVICE for this local demo.")

    import psycopg
    from psycopg import sql

    user = env.get("PGUSER", "postgres")
    port = int(env.get("PGPORT", "5432"))
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", user) or not 1 <= port <= 65535:
        raise ValueError("Set PGUSER to a simple local user and PGPORT to a valid port.")
    if not env.get("PGPASSWORD"):
        env["PGPASSWORD"] = getpass.getpass(f"Local PostgreSQL password for {user}: ")
    name = "ub_orders_" + secrets.token_hex(8)
    env.update(PGUSER=user, PGPORT=str(port), ORDERS_DEMO_DB=name)
    with psycopg.connect(
        host="127.0.0.1",
        port=port,
        user=user,
        password=env["PGPASSWORD"],
        dbname="postgres",
        autocommit=True,
        connect_timeout=5,
    ) as admin:
        print(f"Creating disposable database {name}")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield env, f"postgresql+psycopg://{user}@127.0.0.1:{port}/{name}"
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            print(f"Removed disposable database {name}")


def run(root, env, url, runs):
    source = (HERE / "shop.py").read_text(encoding="utf-8")
    shop = root / "shop.py"
    shop.write_text(source, encoding="utf-8")
    shutil.copyfile(HERE / "scenario.py", root / "scenario.py")
    config = (
        f'app = "shop:application"\ninterface = "wsgi"\nreset = "shop:seed"\ndatabase = "{url}"\n'
    )
    (root / "unbroken.toml").write_text(config, encoding="utf-8")

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "unbroken", *args],
            cwd=root,
            check=False,
            env=env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=90,
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    first = cli("record", "orders", "--port", port, "--run", "python scenario.py")
    if first.returncode:
        raise RuntimeError(first.stdout + first.stderr)

    def check(label, expected=None):
        start = perf_counter()
        result = cli("check", "--format", "json")
        elapsed = (perf_counter() - start) * 1000
        if result.returncode != (1 if expected else 0):
            raise RuntimeError(f"{label}: {result.stdout} {result.stderr}")
        (tape,) = json.loads(result.stdout)["tapes"]
        if tape["requests"] != 2:
            raise RuntimeError(f"Expected exactly two requests: {tape}")
        if expected:
            (change,) = tape["changed"]
            paths = [item["path"] for item in change["changes"]]
            if (
                change["status"] != {"before": 200, "after": 200}
                or change["index"] != (1 if expected == "body.stock" else 2)
                or paths != [expected]
            ):
                raise RuntimeError(f"Unexpected report: {change}")
            print(f"PASS {label}: HTTP 200 -> 200, changed {paths}")
        elif label:
            print(f"PASS {label}: two requests unchanged")
        return elapsed

    check("baseline")
    mutations = [
        (
            "response type",
            '"stock": item.stock',
            '"stock": str(item.stock)',
            "body.stock",
        ),
        ("missing write", 'item.save(update_fields=["stock"])', "pass", "db.products"),
    ]
    for label, old, new, expected in mutations:
        if source.count(old) != 1:
            raise RuntimeError(f"Update the demo mutation for {label}")
        shop.write_text(source.replace(old, new), encoding="utf-8")
        check(label, expected)
    shop.write_text(source, encoding="utf-8")
    check("restored")
    if runs:
        times = [check("") for _ in range(runs)]
        print(f"{runs} clean two-request CLI checks, milliseconds including process startup")
        print("Samples:", ", ".join(f"{t:.1f}" for t in times))
        print(f"Median: {statistics.median(times):.1f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--postgres",
        action="store_true",
        help="Use a local disposable PostgreSQL database",
    )
    parser.add_argument("--runs", type=int, default=0, help="Extra clean replays to time")
    args = parser.parse_args()
    if args.runs < 0:
        parser.error("Use a non-negative run count")
    with tempfile.TemporaryDirectory() as temp, sandbox(args.postgres) as (env, url):
        run(Path(temp), env, url, args.runs)
