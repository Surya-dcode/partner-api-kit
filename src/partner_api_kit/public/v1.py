"""Version 1 of the public schema.

Rules every model here follows:

* ``id`` fields are public ids with a type prefix (``wo_``, ``site_``, ``tech_``). They
  never change and are never row ids.
* Units are in the field name (``estimated_duration_minutes``).
* Every nullable field says in its description what null means. Zero is never used to
  mean "unknown".
* Times are ISO 8601 in UTC with a ``Z`` suffix and millisecond precision.

Adding an optional field or a new endpoint is allowed within v1. Removing or renaming a
field, changing its type, or making a request field required needs v2. The CI check in
``compat.py`` enforces this against ``openapi/v1.json``.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer, WithJsonSchema

from partner_api_kit.clock import format_utc

UtcTime = Annotated[
    AwareDatetime,
    PlainSerializer(format_utc, return_type=str, when_used="json"),
    WithJsonSchema(
        {"type": "string", "format": "date-time", "examples": ["2026-03-02T14:00:00.000Z"]}
    ),
]


class WorkOrderStatus(StrEnum):
    open = "open"
    scheduled = "scheduled"
    in_progress = "in_progress"
    completed = "completed"
    cancelled = "cancelled"


class Priority(StrEnum):
    low = "low"
    normal = "normal"
    urgent = "urgent"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkOrderV1(_Model):
    id: str = Field(description="Public work order id, e.g. wo_7mq3k2x9d4hv8f1c. Never changes.")
    site_id: str = Field(description="Public id of the site where the work happens.")
    technician_id: str | None = Field(
        description="Public id of the assigned technician. Null means nobody is assigned yet."
    )
    status: WorkOrderStatus
    priority: Priority
    summary: str = Field(description="One line describing the job.")
    scheduled_start_at: UtcTime | None = Field(
        description="When the visit is booked to start. Null means it has not been scheduled."
    )
    estimated_duration_minutes: int | None = Field(
        ge=1,
        description="Expected time on site in minutes. Null means there is no estimate. Never 0.",
    )
    created_at: UtcTime
    updated_at: UtcTime = Field(
        description="Last time any field of this work order changed. Drives incremental sync."
    )


class SiteV1(_Model):
    id: str = Field(description="Public site id, e.g. site_q8d2m4w7x1z9k3fh.")
    name: str
    street: str
    city: str
    region: str = Field(description="State, province or region.")
    postal_code: str
    country: str = Field(description="ISO 3166-1 alpha-2 country code.")
    timezone: str = Field(description="IANA time zone of the site, e.g. America/Chicago.")
    updated_at: UtcTime


T = TypeVar("T")


class Page(_Model, Generic[T]):
    data: list[T]
    has_more: bool = Field(description="True when another page is available right now.")
    next_cursor: str = Field(
        description="Opaque. Pass it as `cursor` to get the next page. Always present: "
        "store the last one and pass it later to receive only what changed since."
    )


class StatusUpdateRequestV1(_Model):
    status: Literal["scheduled", "in_progress", "completed", "cancelled"]
    occurred_at: UtcTime = Field(description="When it happened in the field. Must include a zone.")
    note: str | None = Field(
        default=None, max_length=2000, description="Free text from the technician. Optional."
    )


class StatusUpdateV1(_Model):
    id: str = Field(description="Public id of this status update, e.g. su_...")
    work_order_id: str
    status: WorkOrderStatus
    occurred_at: UtcTime
    received_at: UtcTime = Field(description="When the API accepted the update.")
    note: str | None = Field(description="Null when no note was sent.")


class ErrorBody(_Model):
    code: str = Field(description="Stable machine-readable code. See the error table.")
    message: str = Field(description="Human-readable. May change; do not parse it.")
    request_id: str


class ErrorResponse(_Model):
    error: ErrorBody


class WebhookEventV1(_Model):
    id: str = Field(description="Event id, e.g. evt_... The same event keeps its id on retries.")
    type: Literal["work_order.updated"]
    created_at: UtcTime
    data: WorkOrderV1
