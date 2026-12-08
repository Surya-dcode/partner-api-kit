import random
import threading
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from partner_api_kit import create_app, db, service
from partner_api_kit.clock import FakeClock, SystemClock
from partner_api_kit.config import Settings
from partner_api_kit.ids import IdFactory
from partner_api_kit.pagination import encode_cursor

T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)


def _all_pages(client, headers, limit, cursor=None, params=None):
    seen, pages = [], 0
    while True:
        query = dict(params or {}, limit=limit)
        if cursor:
            query = {"limit": limit, "cursor": cursor}
        body = client.get("/v1/work_orders", params=query, headers=headers).json()
        seen += body["data"]
        cursor = body["next_cursor"]
        pages += 1
        if not body["has_more"]:
            return seen, cursor, pages


def test_rows_sharing_one_updated_at_are_not_skipped_at_page_boundaries(demo, client, auth):
    # A bulk import can give many rows the same timestamp.
    with demo.ctx.sessions.begin() as s:
        site = s.scalars(select(db.Site)).first()
        for i in range(7):
            s.add(
                db.WorkOrder(
                    public_id=f"wo_bulk{i:02d}", site_id=site.id, state="NEW", priority=2,
                    title=f"bulk {i}", est_duration_s=0, created_at=T0, updated_at=T0,
                )
            )  # fmt: skip
    seen, _, pages = _all_pages(client, auth, limit=3)
    ids = [r["id"] for r in seen]
    assert len(ids) == len(set(ids)) == 12
    assert pages == 4
    assert [i for i in ids if i.startswith("wo_bulk")] == [f"wo_bulk{i:02d}" for i in range(7)]


def test_updated_since_is_inclusive_and_requires_a_zone(demo, client, auth):
    all_rows, _, _ = _all_pages(client, auth, limit=50)
    third = all_rows[2]["updated_at"]
    body = client.get("/v1/work_orders", params={"updated_since": third}, headers=auth).json()
    assert [r["id"] for r in body["data"]] == [r["id"] for r in all_rows[2:]]
    r = client.get("/v1/work_orders", params={"updated_since": "2026-03-02 13:00"}, headers=auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_parameter"


def test_cursor_and_parameter_errors(client, auth):
    for params, code in [
        ({"cursor": "not-a-cursor"}, "invalid_cursor"),
        ({"cursor": encode_cursor(T0, "x")[:-3]}, "invalid_cursor"),
        ({"cursor": encode_cursor(T0, "x"), "updated_since": "2026-03-02T00:00:00Z"}, None),
        ({"limit": 0}, "invalid_parameter"),
        ({"limit": 201}, "invalid_parameter"),
    ]:
        r = client.get("/v1/work_orders", params=params, headers=auth)
        assert r.status_code == 400, params
        if code:
            assert r.json()["error"]["code"] == code


def test_stored_cursor_returns_only_later_changes(demo, client, auth):
    _, cursor, _ = _all_pages(client, auth, limit=2)
    body = client.get("/v1/work_orders", params={"cursor": cursor}, headers=auth).json()
    assert body == {"data": [], "has_more": False, "next_cursor": cursor}
    demo.clock.advance(minutes=1)
    with demo.ctx.sessions.begin() as s:
        service.update_work_order(s, demo.clock, demo.ctx.ids, demo.work_order_ids[1], priority=3)
    body = client.get("/v1/work_orders", params={"cursor": cursor}, headers=auth).json()
    assert [(r["id"], r["priority"]) for r in body["data"]] == [(demo.work_order_ids[1], "urgent")]


def test_change_stamps_stay_monotonic_when_the_clock_steps_back(demo):
    stamps = []
    for step in (0, -3600, 0):
        demo.clock.advance(seconds=step)
        with demo.ctx.sessions.begin() as s:
            row = service.update_work_order(
                s, demo.clock, demo.ctx.ids, demo.work_order_ids[0], priority=1
            )
            stamps.append(row.updated_at)
    assert stamps[0] < stamps[1] < stamps[2]


def test_no_record_is_missed_while_another_thread_keeps_updating(tmp_path):
    """Page through while four writers update random rows. Every row must be seen, and the
    copy built from the pages (newest updated_at wins) must equal the database at the end."""
    url = f"sqlite:///{tmp_path / 'sync.db'}"
    engine = db.make_engine(url)
    db.create_schema(engine, datetime.now(UTC) - timedelta(days=1))
    clock = SystemClock()
    ids = IdFactory(random.Random(1))
    app = create_app(
        Settings(env="development", database_url=url), engine=engine, clock=clock, ids=ids
    )
    ctx = app.state.ctx
    with ctx.sessions.begin() as s:
        site = service.create_site(
            s, clock, ids, name="S", street="1 A St", city="C", region="R",
            postal_code="1", country="US", tz_name="UTC",
        )  # fmt: skip
    public_ids = []
    for i in range(150):
        with ctx.sessions.begin() as s:
            row = service.create_work_order(s, clock, ids, site=s.merge(site), title=f"job {i}")
            public_ids.append(row.public_id)
    key = ctx.keys.create("p", ["read:work_orders"], rate_limit_per_minute=100000)
    headers = {"Authorization": f"Bearer {key.token}"}
    client = TestClient(app)

    stop = threading.Event()
    writes = [0]

    def writer(seed):
        rng = random.Random(seed)
        while not stop.is_set():
            with ctx.sessions.begin() as s:
                service.update_work_order(
                    s, clock, ids, rng.choice(public_ids), priority=rng.choice([1, 2, 3])
                )
            with lock:
                writes[0] += 1

    lock = threading.Lock()
    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    local: dict[str, dict] = {}
    cursor = None
    try:
        for _ in range(3):  # three full syncs while writes continue
            rows, cursor, _ = _all_pages(client, headers, limit=7, cursor=cursor)
            for r in rows:
                if r["id"] not in local or r["updated_at"] >= local[r["id"]]["updated_at"]:
                    local[r["id"]] = r
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    rows, cursor, _ = _all_pages(client, headers, limit=7, cursor=cursor)  # catch up
    for r in rows:
        if r["updated_at"] >= local.get(r["id"], r)["updated_at"]:
            local[r["id"]] = r

    assert writes[0] > 50, "writer did not overlap with the reads"
    assert set(local) == set(public_ids)
    with ctx.sessions() as s:
        truth = {w.public_id: w.priority for w in s.scalars(select(db.WorkOrder)).unique().all()}
    names = {1: "low", 2: "normal", 3: "urgent"}
    assert {k: v["priority"] for k, v in local.items()} == {k: names[v] for k, v in truth.items()}


def test_fake_clock_refuses_naive_times():
    import pytest

    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 1, 1))
