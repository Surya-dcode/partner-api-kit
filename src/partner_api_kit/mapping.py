"""The only place that knows both the internal tables and the public schema.

When an internal column is renamed, retyped or split, this file changes and the public
models do not. ``tests/test_contracts.py`` and the checked-in ``openapi/v1.json`` catch it
if a change here leaks out.
"""

from __future__ import annotations

from partner_api_kit import db
from partner_api_kit.public.v1 import (
    Priority,
    SiteV1,
    StatusUpdateV1,
    WorkOrderStatus,
    WorkOrderV1,
)

STATE_TO_STATUS = {
    "NEW": WorkOrderStatus.open,
    "SCHED": WorkOrderStatus.scheduled,
    "WIP": WorkOrderStatus.in_progress,
    "DONE": WorkOrderStatus.completed,
    "CXL": WorkOrderStatus.cancelled,
}
STATUS_TO_STATE = {status.value: state for state, status in STATE_TO_STATUS.items()}

PRIORITY = {1: Priority.low, 2: Priority.normal, 3: Priority.urgent}


def duration_minutes(seconds: int | None) -> int | None:
    """Legacy rows store 0 for "no estimate". Publish that as null, never as 0."""
    if not seconds:
        return None
    return max(1, round(seconds / 60))


def work_order(row: db.WorkOrder) -> WorkOrderV1:
    return WorkOrderV1(
        id=row.public_id,
        site_id=row.site.public_id,
        technician_id=row.assignee.public_id if row.assignee else None,
        status=STATE_TO_STATUS[row.state],
        priority=PRIORITY[row.priority],
        summary=row.title,
        scheduled_start_at=row.sched_start,
        estimated_duration_minutes=duration_minutes(row.est_duration_s),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def site(row: db.Site) -> SiteV1:
    return SiteV1(
        id=row.public_id,
        name=row.name,
        street=row.street,
        city=row.city,
        region=row.region,
        postal_code=row.postal_code,
        country=row.country,
        timezone=row.tz_name,
        updated_at=row.updated_at,
    )


def status_update(row: db.StatusUpdate) -> StatusUpdateV1:
    return StatusUpdateV1(
        id=row.public_id,
        work_order_id=row.work_order.public_id,
        status=STATE_TO_STATUS[row.state],
        occurred_at=row.occurred_at,
        received_at=row.received_at,
        note=row.note,
    )
