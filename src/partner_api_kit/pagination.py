"""Cursor pagination and incremental sync over (updated_at, public_id).

Rows are returned in ascending (updated_at, public_id) order and a cursor holds the
position of the last row returned. The next page is every row strictly after that
position. Three properties follow:

* Rows that share an ``updated_at`` are split across pages by ``public_id``, so none are
  skipped at a page boundary (an ``updated_at > last`` cursor would skip them).
* A row updated while a client is paging moves to the end of the order, so the client
  sees it again later with its new values. Nothing already behind the cursor is missed.
* The last cursor of a sync is a resume point: passing it later returns only rows that
  changed since. ``service.begin_change`` makes sure no write can commit behind it.
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from partner_api_kit import db
from partner_api_kit.errors import ApiError

CURSOR_VERSION = 1


def encode_cursor(updated_at: datetime, public_id: str) -> str:
    raw = json.dumps(
        {"v": CURSOR_VERSION, "t": updated_at.isoformat(timespec="microseconds"), "i": public_id},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if data.get("v") != CURSOR_VERSION or not isinstance(data.get("i"), str):
            raise ValueError("bad cursor fields")
        when = datetime.fromisoformat(data["t"])
        if when.tzinfo is None:
            raise ValueError("cursor time has no zone")
        return when, data["i"]
    except (ValueError, TypeError, AttributeError, binascii.Error, json.JSONDecodeError) as exc:
        raise ApiError("invalid_cursor") from exc


def parse_updated_since(value: str) -> datetime:
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError as exc:
        raise ApiError(
            "invalid_parameter", "updated_since must be ISO 8601, e.g. 2026-03-02T14:00:00Z."
        ) from exc
    if when.tzinfo is None:
        raise ApiError(
            "invalid_parameter",
            "updated_since needs a time zone (end it with Z for UTC); naive times are ambiguous.",
        )
    return when


def page_work_orders(
    session: Session, after: tuple[datetime, str], limit: int
) -> tuple[list[db.WorkOrder], bool, str]:
    """Return (rows, has_more, next_cursor) for rows strictly after ``after``."""
    when, last_id = after
    query = (
        select(db.WorkOrder)
        .where(
            or_(
                db.WorkOrder.updated_at > when,
                and_(db.WorkOrder.updated_at == when, db.WorkOrder.public_id > last_id),
            )
        )
        .order_by(db.WorkOrder.updated_at, db.WorkOrder.public_id)
        .limit(limit + 1)
    )
    rows = list(session.scalars(query).unique())
    has_more = len(rows) > limit
    rows = rows[:limit]
    if rows:
        next_cursor = encode_cursor(rows[-1].updated_at, rows[-1].public_id)
    else:
        next_cursor = encode_cursor(when, last_id)
    return rows, has_more, next_cursor
