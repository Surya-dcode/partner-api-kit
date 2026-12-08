import threading

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from partner_api_kit import db
from partner_api_kit.demo import build_demo, visit_day

BODY = {"status": "in_progress", "occurred_at": "2026-03-03T14:04:30Z", "note": "On site"}


def _post(client, demo, auth, key, body=BODY, wo=0):
    headers = dict(auth)
    if key is not None:
        headers["Idempotency-Key"] = key
    url = f"/v1/work_orders/{demo.work_order_ids[wo]}/status_updates"
    return client.post(url, headers=headers, json=body)


def _count(demo, model):
    with demo.ctx.sessions() as s:
        return s.scalar(select(func.count()).select_from(model))


def test_same_key_same_body_returns_the_stored_response_and_writes_once(demo, client, auth):
    visit_day(demo)
    first = _post(client, demo, auth, "key-1")
    assert first.status_code == 201
    assert "Idempotent-Replayed" not in first.headers
    demo.clock.advance(minutes=5)
    again = _post(client, demo, auth, "key-1")
    assert again.status_code == 201
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    assert _count(demo, db.StatusUpdate) == 1
    assert _count(demo, db.OutboxMessage) == 1


def test_equivalent_json_counts_as_the_same_body(demo, client, auth):
    _post(client, demo, auth, "key-1")
    same = {
        "note": "On site",
        "occurred_at": "2026-03-03T14:04:30.000+00:00",
        "status": "in_progress",
    }
    assert _post(client, demo, auth, "key-1", body=same).headers["Idempotent-Replayed"] == "true"


def test_same_key_different_body_is_409(demo, client, auth):
    _post(client, demo, auth, "key-1")
    r = _post(client, demo, auth, "key-1", body={**BODY, "note": "different"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_key_reused"
    assert _count(demo, db.StatusUpdate) == 1


def test_same_key_on_another_work_order_is_409(demo, client, auth):
    _post(client, demo, auth, "key-1", wo=0)
    assert _post(client, demo, auth, "key-1", wo=4).status_code == 409


def test_missing_key_is_400(demo, client, auth):
    r = _post(client, demo, auth, None)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "idempotency_key_required")
    assert _count(demo, db.StatusUpdate) == 0


def test_keys_are_scoped_per_consumer(demo, client, auth):
    other = demo.ctx.keys.create("other-partner", ["write:status"])
    _post(client, demo, auth, "shared-key")
    r = _post(
        client, demo, {"Authorization": f"Bearer {other.token}"}, "shared-key",
        body={**BODY, "status": "cancelled"}, wo=1,
    )  # fmt: skip
    assert r.status_code == 201
    assert "Idempotent-Replayed" not in r.headers


def test_errors_are_not_stored_so_a_fixed_retry_runs(demo, client, auth):
    bad = _post(client, demo, auth, "key-1", body={**BODY, "status": "completed"})
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "invalid_status_transition"
    assert _count(demo, db.IdempotencyRecord) == 0
    assert _post(client, demo, auth, "key-2").status_code == 201
    done = _post(client, demo, auth, "key-1", body={**BODY, "status": "completed"})
    assert done.status_code == 201


def test_validation_errors_use_the_api_error_shape(demo, client, auth):
    r = _post(client, demo, auth, "k", body={"status": "teleported", "occurred_at": "x"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_failed"
    r = _post(client, demo, auth, "k", body={**BODY, "occurred_at": "2026-03-03T14:04:30"})
    assert r.status_code == 422


def test_concurrent_requests_with_one_key_run_once(tmp_path):
    demo = build_demo(database_url=f"sqlite:///{tmp_path / 'idem.db'}")
    client = TestClient(demo.app)
    auth = {"Authorization": f"Bearer {demo.partner_key.token}"}
    results = []
    barrier = threading.Barrier(8)

    def call():
        barrier.wait()
        results.append(_post(client, demo, auth, "same-key"))

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in results) == [201] * 8
    assert len({r.json()["id"] for r in results}) == 1
    assert sum("Idempotent-Replayed" in r.headers for r in results) == 7
    assert _count(demo, db.StatusUpdate) == 1


def test_a_key_is_replayed_within_the_ttl(demo, client, auth):
    first = _post(client, demo, auth, "key-1")
    demo.clock.advance(hours=23, minutes=59)
    again = _post(client, demo, auth, "key-1")
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()


def test_after_the_ttl_the_same_key_runs_again(demo, client, auth):
    first = _post(client, demo, auth, "key-1", body={**BODY, "status": "cancelled"}, wo=2)
    demo.clock.advance(hours=24)
    again = _post(client, demo, auth, "key-1", body={**BODY, "status": "cancelled"}, wo=3)
    assert again.status_code == 201
    assert "Idempotent-Replayed" not in again.headers
    assert again.json()["id"] != first.json()["id"]
    assert _count(demo, db.IdempotencyRecord) == 1  # the expired record was replaced


def test_after_the_ttl_a_different_body_is_accepted_not_409(demo, client, auth):
    _post(client, demo, auth, "key-1")
    demo.clock.advance(hours=25)
    r = _post(client, demo, auth, "key-1", body={**BODY, "status": "completed"})
    assert r.status_code == 201
    assert r.json()["status"] == "completed"


def test_concurrent_reuse_of_an_expired_key_runs_once(tmp_path):
    demo = build_demo(database_url=f"sqlite:///{tmp_path / 'idem.db'}")
    client = TestClient(demo.app)
    auth = {"Authorization": f"Bearer {demo.partner_key.token}"}
    _post(client, demo, auth, "same-key", body={**BODY, "status": "cancelled"}, wo=2)
    demo.clock.advance(hours=30)
    results = []
    barrier = threading.Barrier(6)

    def call():
        barrier.wait()
        results.append(_post(client, demo, auth, "same-key"))

    threads = [threading.Thread(target=call) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r.status_code for r in results] == [201] * 6
    assert len({r.json()["id"] for r in results}) == 1
    assert _count(demo, db.StatusUpdate) == 2
