from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from partner_api_kit import contracts, mapping
from partner_api_kit.demo import PROVIDER_STATES, build_demo

ROOT = Path(__file__).resolve().parents[1]
RECORDINGS = sorted((ROOT / "contracts").glob("*.json"))


def _replay(recording):
    demo = build_demo()
    states = {name: (lambda fn=fn: fn(demo)) for name, fn in PROVIDER_STATES.items()}
    client = TestClient(demo.app, raise_server_exceptions=False)
    return contracts.replay(client, demo.partner_key.token, recording["interactions"], states)


@pytest.mark.parametrize("path", RECORDINGS, ids=lambda p: p.stem)
def test_recorded_partner_traffic_still_works(path):
    assert _replay(contracts.load(path)) == []


def test_recording_covers_sync_writes_and_retries():
    recording = contracts.load(RECORDINGS[0])
    requests = [i["request"] for i in recording["interactions"] if "request" in i]
    assert any("cursor=" in r["query"] for r in requests)
    posts = [r for r in requests if r["method"] == "POST"]
    assert len(posts) == 2 and posts[0] == posts[1]  # a retry with the same key


def test_a_semantic_change_fails_the_contract(monkeypatch):
    """Publishing seconds instead of minutes keeps the type, so only values catch it."""
    original = mapping.duration_minutes
    monkeypatch.setattr(mapping, "duration_minutes", lambda s: original(s) and s)
    problems = _replay(contracts.load(RECORDINGS[0]))
    assert any("estimated_duration_minutes: 10800, recorded 180" in p for p in problems)


def test_a_dropped_field_fails_the_contract(monkeypatch):
    original = mapping.work_order

    def without_priority(row):
        model = original(row)
        data = model.model_dump()
        data.pop("priority")
        return model.model_construct(**data)

    monkeypatch.setattr(mapping, "work_order", without_priority)
    problems = _replay(contracts.load(RECORDINGS[0]))
    assert any(p.endswith(".priority: missing") for p in problems)


def test_compatible_allows_new_fields_and_opaque_values():
    recorded = {"data": [{"id": "wo_1"}], "next_cursor": "abc"}
    actual = {"data": [{"id": "wo_1", "new_field": 1}], "next_cursor": "xyz", "extra": True}
    assert contracts.compatible(recorded, actual) == []
    assert contracts.compatible(recorded, {"data": [{"id": 1}], "next_cursor": "x"}) == [
        "$.data[0].id: type int, recorded str"
    ]
