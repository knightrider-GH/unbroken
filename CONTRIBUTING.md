# Contributing

Thanks for taking a look. Issues and pull requests are both welcome.

## Setting up

```bash
git clone https://github.com/knightrider-GH/unbroken
cd unbroken
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e . pytest flask fastapi uvicorn sqlalchemy ruff mypy
```

(With uv: `uv sync` then `uv run pytest`.)

## Running the checks

```bash
pytest                      # unit tests plus end-to-end runs against small Flask/FastAPI apps
ruff check src tests
ruff format src tests
mypy src
```

The end-to-end tests in `tests/test_end_to_end.py` start real servers on free ports and run the CLI in a
subprocess, the same way you would. They take about a minute.

## Trying it by hand

The apps in `examples/` are small enough to read in a couple of minutes, and each has a script that drives it:

```bash
cd examples/flask_notes
unbroken record demo --run "python scenario.py"
# edit app.py
unbroken check
```

## Where things live

| Module | Does |
|---|---|
| `cli.py` | Commands and terminal output wiring |
| `recorder.py` | WSGI/ASGI middleware and the recording server |
| `worker.py`, `replay.py` | Replaying in a fresh process; WSGI/ASGI callers; carrying tokens forward |
| `runner.py` | Starting workers, timeouts, SQLite seed swapping, the project lock |
| `diff.py`, `timeequiv.py` | Comparing exchanges; the "now equals now" rule; learning noise |
| `state.py` | Database snapshots, row diffs, seeds, backups |
| `core.py` | Settling, checking and approving tapes |
| `report.py` | Text, markdown, JSON and agent output |

[docs/how-it-works.md](docs/how-it-works.md) explains the ideas behind them.

## Pull requests

- Please add a test that fails without your change. For a reporting bug, a tiny app in
  `tests/test_end_to_end.py` is usually the clearest way.
- Keep output wording plain: say what changed and what to do about it.
- If the tape format has to change, bump `FORMAT_VERSION` in `tape.py` and explain why in the PR.
