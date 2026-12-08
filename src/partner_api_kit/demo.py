"""A deterministic demo: fixed clock, seeded ids, a few sites and work orders, two keys.

The handoff doc, the recorded contracts and the example partner all run against this, so
the same inputs always produce the same responses.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import FastAPI

from partner_api_kit import db, service, webhooks
from partner_api_kit.app import AppContext, create_app
from partner_api_kit.clock import FakeClock
from partner_api_kit.config import Settings
from partner_api_kit.ids import IdFactory
from partner_api_kit.keys import IssuedKey

DEMO_START = datetime(2026, 3, 2, 13, 0, tzinfo=UTC)
DEMO_PEPPER = "demo-pepper-for-the-handoff-doc-only-0001"
PARTNER = "acme-scheduling"
WEBHOOK_URL = "https://partner.example/webhooks/field-service"


@dataclass
class Demo:
    app: FastAPI
    ctx: AppContext
    clock: FakeClock
    partner_key: IssuedKey
    readonly_key: IssuedKey
    webhook_secret: str
    work_order_ids: list[str]
    site_ids: list[str]


def build_demo(seed: int = 7, database_url: str = "sqlite://") -> Demo:
    clock = FakeClock(DEMO_START)
    engine = db.make_engine(database_url)
    db.create_schema(engine, clock.now())
    settings = Settings(env="production", database_url=database_url, key_pepper=DEMO_PEPPER)
    app = create_app(
        settings,
        engine=engine,
        clock=clock,
        ids=IdFactory(random.Random(seed)),
        request_ids=IdFactory(random.Random(seed + 1)),
    )
    ctx: AppContext = app.state.ctx
    sites, orders = _seed(ctx, clock)
    partner_key = ctx.keys.create(
        PARTNER, ["read:work_orders", "read:sites", "write:status"], rate_limit_per_minute=120
    )
    readonly_key = ctx.keys.create("acme-reporting", ["read:work_orders"], rate_limit_per_minute=60)
    _, secret = webhooks.add_endpoint(
        ctx.sessions, ctx.ids, clock, PARTNER, WEBHOOK_URL, ["work_order.updated"]
    )
    clock.advance(minutes=5)
    return Demo(app, ctx, clock, partner_key, readonly_key, secret, orders, sites)


def reassign_cooler_job(demo: Demo) -> None:
    """20 minutes on, a dispatcher assigns and schedules the unassigned cooler job."""
    demo.clock.advance(minutes=20)
    with demo.ctx.sessions.begin() as session:
        luis = session.query(db.Technician).filter_by(full_name="Luis Mendes").one()
        service.update_work_order(
            session,
            demo.clock,
            demo.ctx.ids,
            demo.work_order_ids[2],
            assigned_technician_id=luis.id,
            state="SCHED",
            sched_start=datetime(2026, 3, 4, 19, tzinfo=UTC),
            est_duration_s=3600,
        )


def visit_day(demo: Demo) -> None:
    """Move the clock to the morning of the first visit."""
    demo.clock.set(datetime(2026, 3, 3, 14, 6, tzinfo=UTC))


# Named steps between requests, so recordings and docs can say "given ..." and a replay
# can reproduce the same server state. Contract tests call these "provider states".
PROVIDER_STATES = {
    "cooler job reassigned": reassign_cooler_job,
    "visit day": visit_day,
}


def _seed(ctx: AppContext, clock: FakeClock) -> tuple[list[str], list[str]]:
    ids = ctx.ids
    with ctx.sessions.begin() as s:
        clinic = service.create_site(
            s,
            clock,
            ids,
            name="Riverside Clinic",
            street="410 W Lake St",
            city="Chicago",
            region="IL",
            postal_code="60606",
            country="US",
            tz_name="America/Chicago",
        )
        warehouse = service.create_site(
            s,
            clock,
            ids,
            name="Harbor Street Warehouse",
            street="88 S Harbor Dr",
            city="Milwaukee",
            region="WI",
            postal_code="53207",
            country="US",
            tz_name="America/Chicago",
        )
        dana = service.create_technician(s, ids, "Dana Okafor")
        luis = service.create_technician(s, ids, "Luis Mendes")
        site_ids = [clinic.public_id, warehouse.public_id]

    def day(d: int, h: int) -> datetime:
        return datetime(2026, 3, d, h, tzinfo=UTC)

    # est_duration_s of 0 is how legacy rows say "no estimate"; the API shows it as null.
    specs = [
        (clinic, "Replace rooftop HVAC compressor", 3, dana, day(3, 14), 10800),
        (clinic, "Quarterly fire alarm inspection", 2, luis, day(4, 15), 5400),
        (clinic, "Walk-in cooler door gasket leaking", 2, None, None, 0),
        (warehouse, "Dock door 4 sensor fault", 1, None, None, 2700),
        (warehouse, "Emergency generator load test", 2, dana, day(5, 13), 14400),
    ]
    order_ids = []
    for site, title, priority, tech, start, seconds in specs:
        clock.advance(minutes=7)
        with ctx.sessions.begin() as s:
            row = service.create_work_order(
                s,
                clock,
                ids,
                site=s.merge(site),
                title=title,
                priority=priority,
                technician=s.merge(tech) if tech else None,
                sched_start=start,
                est_duration_s=seconds,
            )
            order_ids.append(row.public_id)
    return site_ids, order_ids
