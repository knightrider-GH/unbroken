"""Which of the app's routes are exercised by the recorded tapes.

Runs inside the worker (it needs the imported app). Flask, Starlette-based
apps (FastAPI, Starlette) and Django are understood; anything else reports
that coverage isn't available.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

SKIP_METHODS = {"HEAD", "OPTIONS"}


def routes_for(
    app: Any, requests: list[dict[str, Any]]
) -> tuple[str, list[dict[str, str]], list[str | None]]:
    if hasattr(app, "url_map") and hasattr(app, "view_functions"):
        return _flask(app, requests)
    router = getattr(app, "router", None)
    if router is not None and hasattr(router, "routes"):
        return _starlette(app, requests)
    if type(app).__module__.startswith("django."):
        return _django(requests)
    return "unknown", [], [None] * len(requests)


def _flask(
    app: Any, requests: list[dict[str, Any]]
) -> tuple[str, list[dict[str, str]], list[str | None]]:
    from werkzeug.exceptions import HTTPException
    from werkzeug.routing import RequestRedirect

    routes = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        for method in sorted((rule.methods or set()) - SKIP_METHODS):
            routes.append({"method": method, "path": rule.rule})
    adapter = app.url_map.bind("localhost")
    matches: list[str | None] = []
    for req in requests:
        method = req.get("method", "GET")
        try:
            rule, _ = adapter.match(unquote(req.get("path", "/")), method=method, return_rule=True)
        except (HTTPException, RequestRedirect):
            matches.append(None)
            continue
        if method in SKIP_METHODS:
            matches.append(None)
        else:
            matches.append(f"{method} {rule.rule}")
    return "Flask", routes, matches


def _starlette(
    app: Any, requests: list[dict[str, Any]]
) -> tuple[str, list[dict[str, str]], list[str | None]]:
    from starlette.routing import Match, Mount

    def walk(routes: list[Any], prefix: str) -> list[tuple[str, str]]:
        found = []
        for route in routes:
            if isinstance(route, Mount):
                found.extend(walk(list(getattr(route, "routes", []) or []), prefix + route.path))
                continue
            methods = getattr(route, "methods", None)
            path = getattr(route, "path", None)
            if methods and path is not None:
                for method in sorted(set(methods) - SKIP_METHODS):
                    found.append((method, prefix + path))
        return found

    def match(routes: list[Any], scope: dict[str, Any], prefix: str) -> str | None:
        for route in routes:
            try:
                result, child = route.matches(scope)
            except Exception:
                continue
            if result != Match.FULL:
                continue
            if isinstance(route, Mount):
                inner = list(getattr(route, "routes", []) or [])
                if not inner:
                    return None
                return match(inner, {**scope, **child}, prefix + route.path)
            return f"{scope['method']} {prefix}{route.path}"
        return None

    top = list(app.router.routes)
    routes = [{"method": m, "path": p} for m, p in walk(top, "")]
    matches: list[str | None] = []
    for req in requests:
        method = req.get("method", "GET")
        if method in SKIP_METHODS:
            matches.append(None)
            continue
        path = unquote(req.get("path", "/"))
        scope = {"type": "http", "path": path, "root_path": "", "method": method, "headers": []}
        matches.append(match(top, scope, ""))
    name = "FastAPI" if type(app).__name__ == "FastAPI" else type(app).__name__
    return name, routes, matches


def _django(requests: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]], list[str | None]]:
    from django.urls import Resolver404, get_resolver, resolve
    from django.urls.resolvers import URLPattern, URLResolver

    def walk(patterns: list[Any], prefix: str) -> list[str]:
        out = []
        for p in patterns:
            if isinstance(p, URLResolver):
                out.extend(walk(p.url_patterns, prefix + str(p.pattern)))
            elif isinstance(p, URLPattern):
                out.append(prefix + str(p.pattern))
        return out

    routes = [
        {"method": "*", "path": "/" + r.lstrip("^").rstrip("$")}
        for r in walk(get_resolver().url_patterns, "")
    ]
    matches: list[str | None] = []
    for req in requests:
        try:
            found = resolve(unquote(req.get("path", "/")))
        except Resolver404:
            matches.append(None)
            continue
        matches.append("* /" + (found.route or "").lstrip("^").rstrip("$"))
    return "Django", routes, matches
