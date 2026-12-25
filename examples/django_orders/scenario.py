"""Exercise the two endpoints once against the local recording server."""

import json
import os
from urllib.request import ProxyHandler, Request, build_opener

base = os.environ["UNBROKEN_URL"]
client = build_opener(ProxyHandler({}))
for method, path, expected in [
    ("GET", "/inventory/", {"stock": 2}),
    ("POST", "/reserve/", {"reserved": True}),
]:
    with client.open(Request(base + path, method=method), timeout=10) as response:
        result = json.load(response)
        if response.status != 200 or result != expected:
            raise RuntimeError(f"{method} {path} returned {response.status} {result}")
