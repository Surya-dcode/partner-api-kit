"""The checked-in OpenAPI document and how to keep it in step with the code."""

from __future__ import annotations

import json
from pathlib import Path

from partner_api_kit.app import create_app
from partner_api_kit.config import Settings

SPEC_PATH = Path("openapi/v1.json")


def current_spec() -> dict:
    """The spec the code would serve right now. Needs no database or secrets."""
    app = create_app(Settings(env="development", database_url="sqlite://"))
    return app.openapi()


def render(spec: dict) -> str:
    return json.dumps(spec, indent=2, sort_keys=True) + "\n"


def write(path: Path = SPEC_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(current_spec()))


def is_current(path: Path = SPEC_PATH) -> bool:
    return path.exists() and path.read_text() == render(current_spec())
