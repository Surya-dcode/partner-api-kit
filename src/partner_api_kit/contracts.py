"""Consumer contract tests: replay a partner's recorded requests against the current app.

A recording is the partner's real traffic against the demo data: the requests they send
and the responses they got. Replaying it checks the things a partner's code depends on:

* the same status code;
* every field they received is still there, with the same JSON type and value;
* values they treat as opaque (``next_cursor``, ``request_id``) keep their type, and a
  recorded cursor sent back in a later request must still be accepted.

New fields in a response are fine. That is what makes a change additive.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

OPAQUE_KEYS = {"next_cursor", "request_id"}


def record_hook(interactions: list[dict]):
    """An httpx response hook that appends each exchange to ``interactions``."""

    def hook(response: httpx.Response) -> None:
        response.read()
        request = response.request
        headers = {}
        for name in ("Idempotency-Key",):
            if name in request.headers:
                headers[name] = request.headers[name]
        entry: dict[str, Any] = {
            "request": {
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query.decode() if request.url.query else "",
                "headers": headers,
            },
            "response": {"status": response.status_code, "json": response.json()},
        }
        if request.content:
            entry["request"]["json"] = json.loads(request.content)
        interactions.append(entry)

    return hook


def replay(
    client: httpx.Client,
    token: str,
    interactions: Iterable[dict],
    states: dict[str, Callable[[], None]],
) -> list[str]:
    """Send each recorded request in order. Returns a list of problems, empty if compatible.

    An entry ``{"given": name}`` puts the server into a named state (``states[name]``)
    before the requests that follow, the way it was when they were recorded.
    """
    problems: list[str] = []
    for number, item in enumerate(interactions, start=1):
        if "given" in item:
            states[item["given"]]()
            continue
        req = item["request"]
        url = req["path"] + (f"?{req['query']}" if req["query"] else "")
        headers = {"Authorization": f"Bearer {token}", **req.get("headers", {})}
        if "json" in req:
            response = client.request(req["method"], url, headers=headers, json=req["json"])
        else:
            response = client.request(req["method"], url, headers=headers)
        label = f"#{number} {req['method']} {url}"
        expected = item["response"]
        if response.status_code != expected["status"]:
            got, want = response.status_code, expected["status"]
            problems.append(f"{label}: status {got}, recorded {want}")
            continue
        problems += [f"{label}: {p}" for p in compatible(expected["json"], response.json())]
    return problems


def compatible(recorded: Any, actual: Any, where: str = "$") -> list[str]:
    """Everything in ``recorded`` must still be in ``actual``. Extra keys are allowed."""
    if isinstance(recorded, dict):
        if not isinstance(actual, dict):
            return [f"{where}: expected an object, got {type(actual).__name__}"]
        problems = []
        for key, value in recorded.items():
            if key not in actual:
                problems.append(f"{where}.{key}: missing")
            elif key in OPAQUE_KEYS:
                if type(actual[key]) is not type(value):
                    problems.append(f"{where}.{key}: type changed")
            else:
                problems += compatible(value, actual[key], f"{where}.{key}")
        return problems
    if isinstance(recorded, list):
        if not isinstance(actual, list):
            return [f"{where}: expected a list, got {type(actual).__name__}"]
        if len(recorded) != len(actual):
            return [f"{where}: {len(actual)} items, recorded {len(recorded)}"]
        problems = []
        for i, (r, a) in enumerate(zip(recorded, actual, strict=True)):
            problems += compatible(r, a, f"{where}[{i}]")
        return problems
    if type(recorded) is not type(actual):
        return [f"{where}: type {type(actual).__name__}, recorded {type(recorded).__name__}"]
    if recorded != actual:
        return [f"{where}: {actual!r}, recorded {recorded!r}"]
    return []


def load(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())


def save(path: str | Path, consumer: str, interactions: list[dict]) -> None:
    doc = {
        "consumer": consumer,
        "note": "Recorded from examples/fake_partner by scripts/record_contracts.py. "
        "The Authorization header is not stored; replay uses the demo key.",
        "interactions": interactions,
    }
    Path(path).write_text(json.dumps(doc, indent=2) + "\n")
