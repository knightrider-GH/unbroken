"""unbroken: record how your web API behaves, then find out when a change alters it.

Most people use the command line (``unbroken --help``). From Python::

    import unbroken

    report = unbroken.check()          # replays every tape in the project
    assert report.ok, report.text()
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

__version__ = "1.0.0"

if TYPE_CHECKING:
    from .core import Report


def check(tapes: list[str] | tuple[str, ...] = (), *, project: str | Path | None = None) -> Report:
    """Replay tapes (all of them by default) and return a report.

    ``report.ok`` is True when nothing changed. ``report.text()`` gives the same
    summary the command line prints; ``report.to_json()`` gives the details.
    """
    from .config import load_config
    from .core import check as _check

    config = load_config(Path(project) if project else None)
    return _check(config, tuple(tapes))


__all__ = ["__version__", "check"]
