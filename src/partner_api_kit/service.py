"""Domain writes. Every write goes through ``begin_change`` and emits its webhook events
in the same transaction."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from partner_api_kit import db, mapping, webhooks
from partner_api_kit.clock import Clock
from partner_api_kit.errors import ApiError
from partner_api_kit.ids import IdFactory
from partner_api_kit.public.v1 import StatusUpdateRequestV1, StatusUpdateV1

ALLOWED = {
    "NEW": {"SCHED", "CXL"},
    "SCHED": {"WIP", "CXL"},
    "WIP": {"DONE", "CXL"},
    "DONE": set(),
    "CXL": set(),
}


def begin_change(session: Session, clock: Clock) -> datetime:
    """Lock the change clock row, then return a timestamp for this transaction's writes.

    The UPDATE takes the database write lock (SQLite) or the row lock (Postgres) before the
    time is read, so writers commit in the order of their timestamps. The stamp is also
    forced to be strictly later than the previous one, which keeps it monotonic if the
    system clock steps backwards.
    """
    clock_row = db.ChangeClock
    session.execute(
        update(clock_row).where(clock_row.id == 1).values(last_stamp=clock_row.last_stamp)
    )
    row = session.get(db.ChangeClock, 1, populate_existing=True)
    stamp = max(clock.now(), row.last_stamp + timedelta(microseconds=1))
    row.last_stamp = stamp
    return stamp


def _emit_work_order(session: Session, ids: IdFactory, stamp: datetime, row: db.WorkOrder) -> None:
    session.flush()
    session.refresh(row)
    webhooks.enqueue(session, ids, stamp, "work_order.updated", mapping.work_order(row))


def create_site(session: Session, clock: Clock, ids: IdFactory, **fields) -> db.Site:
    stamp = begin_change(session, clock)
    row = db.Site(public_id=ids.new("site"), created_at=stamp, updated_at=stamp, **fields)
    session.add(row)
    session.flush()
    return row


def create_technician(session: Session, ids: IdFactory, full_name: str) -> db.Technician:
    row = db.Technician(public_id=ids.new("tech"), full_name=full_name)
    session.add(row)
    session.flush()
    return row


def create_work_order(
    session: Session,
    clock: Clock,
    ids: IdFactory,
    *,
    site: db.Site,
    title: str,
    priority: int = 2,
    technician: db.Technician | None = None,
    sched_start: datetime | None = None,
    est_duration_s: int = 0,
) -> db.WorkOrder:
    stamp = begin_change(session, clock)
    row = db.WorkOrder(
        public_id=ids.new("wo"),
        site_id=site.id,
        assigned_technician_id=technician.id if technician else None,
        state="SCHED" if sched_start else "NEW",
        priority=priority,
        title=title,
        sched_start=sched_start,
        est_duration_s=est_duration_s,
        created_at=stamp,
        updated_at=stamp,
    )
    session.add(row)
    _emit_work_order(session, ids, stamp, row)
    return row


def update_work_order(
    session: Session, clock: Clock, ids: IdFactory, public_id: str, **changes
) -> db.WorkOrder:
    """Internal edit (dispatcher reassigns, reschedules...). Bumps updated_at, emits an event."""
    stamp = begin_change(session, clock)
    row = session.scalars(select(db.WorkOrder).where(db.WorkOrder.public_id == public_id)).one()
    for name, value in changes.items():
        setattr(row, name, value)
    row.updated_at = stamp
    _emit_work_order(session, ids, stamp, row)
    return row


def record_status_update(
    session: Session,
    clock: Clock,
    ids: IdFactory,
    consumer: str,
    work_order_id: str,
    request: StatusUpdateRequestV1,
) -> StatusUpdateV1:
    """A partner reports a status change. All checks run before anything is written."""
    stamp = begin_change(session, clock)
    query = select(db.WorkOrder).where(db.WorkOrder.public_id == work_order_id)
    row = session.scalars(query).first()
    if row is None:
        raise ApiError("not_found", f"No work order {work_order_id}.")
    target = mapping.STATUS_TO_STATE[request.status]
    if target not in ALLOWED[row.state]:
        current = mapping.STATE_TO_STATUS[row.state].value
        raise ApiError(
            "invalid_status_transition",
            f"Work order {work_order_id} is {current}; it cannot become {request.status}.",
        )
    row.state = target
    row.updated_at = stamp
    update_row = db.StatusUpdate(
        public_id=ids.new("su"),
        work_order_id=row.id,
        state=target,
        note=request.note,
        occurred_at=request.occurred_at,
        received_at=stamp,
        consumer=consumer,
    )
    session.add(update_row)
    _emit_work_order(session, ids, stamp, row)
    session.refresh(update_row)
    return mapping.status_update(update_row)
