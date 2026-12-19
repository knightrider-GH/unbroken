"""Importing the user's application (and reset hook) from a ``module:attr`` string."""

from __future__ import annotations

import importlib
import inspect
import os
import sys
import traceback
from typing import Any

from .config import ConfigError


class AppImportError(ConfigError):
    """The user's module raised while importing; carries a trimmed traceback."""


def split_spec(spec: str) -> tuple[str, str, bool]:
    """``"pkg.mod:create_app()"`` -> ``("pkg.mod", "create_app", True)``."""
    if ":" not in spec:
        raise ConfigError(
            f"{spec!r} should look like 'module:attribute' (for example 'app:app' "
            "or 'myproject.wsgi:application')."
        )
    module, _, attr = spec.partition(":")
    call = attr.endswith("()")
    if call:
        attr = attr[:-2]
    if not module or not attr:
        raise ConfigError(f"{spec!r} should look like 'module:attribute'.")
    return module.strip(), attr.strip(), call


def load_object(spec: str, *, what: str = "app") -> Any:
    module_name, attr_path, call = split_spec(spec)
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name and module_name.startswith(exc.name):
            raise ConfigError(
                f"Could not import {module_name!r} (from {what} = {spec!r}).\n"
                "Check the module path, that you're running from the project folder, and that "
                "the right virtual environment is active. If your code lives in a src/ folder, "
                'add pythonpath = ["src"] to the settings.'
            ) from None
        raise AppImportError(_trimmed_traceback(f"Importing {module_name!r} failed")) from None
    except Exception:
        raise AppImportError(_trimmed_traceback(f"Importing {module_name!r} failed")) from None

    obj: Any = module
    for part in attr_path.split("."):
        if not hasattr(obj, part):
            hint = _suggest(module)
            raise ConfigError(
                f"{module_name!r} has no attribute {attr_path!r} (from {what} = {spec!r})."
                + (f"\nThings that look like apps in that module: {hint}" if hint else "")
            )
        obj = getattr(obj, part)
    if call:
        try:
            obj = obj()
        except Exception:
            raise AppImportError(_trimmed_traceback(f"Calling {attr_path}() failed")) from None
    return obj


def detect_interface(app: Any, override: str | None = None) -> str:
    if override:
        return override
    module = type(app).__module__ or ""
    if module.startswith(("flask.", "django.core.handlers.wsgi", "werkzeug.")):
        return "wsgi"
    if hasattr(app, "wsgi_app") and not inspect.iscoroutinefunction(getattr(app, "__call__", None)):
        return "wsgi"
    if inspect.iscoroutinefunction(app):
        return "asgi"
    call = getattr(app, "__call__", None)
    if call is not None and inspect.iscoroutinefunction(call):
        return "asgi"
    return "wsgi"


def describe_app(app: Any) -> str:
    cls = type(app)
    return f"{cls.__module__.split('.')[0]}.{cls.__name__}"


def _suggest(module: Any) -> str:
    names = []
    for name, value in vars(module).items():
        if name.startswith("_"):
            continue
        cls = type(value).__name__
        if cls in {
            "Flask",
            "FastAPI",
            "Starlette",
            "Quart",
            "Litestar",
            "WSGIHandler",
            "ASGIHandler",
        }:
            names.append(name)
        elif inspect.isfunction(value) and name in {
            "create_app",
            "make_app",
            "get_app",
            "app_factory",
        }:
            names.append(f"{name}()")
    return ", ".join(names)


_PKG_DIR = os.path.dirname(os.path.abspath(__file__))


def _trimmed_traceback(headline: str) -> str:
    exc_type, exc, tb = sys.exc_info()
    # Drop importlib machinery and our own frames so the user sees their code first.
    frames = [
        f
        for f in traceback.extract_tb(tb)
        if "<frozen importlib" not in f.filename
        and not os.path.abspath(f.filename).startswith(_PKG_DIR)
    ]
    lines = traceback.format_list(frames[-8:])
    detail = "".join(lines) + "".join(traceback.format_exception_only(exc_type, exc))
    return f"{headline}:\n{detail.rstrip()}"
