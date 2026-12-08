"""Every error a partner can get, in one table.

The handoff doc's error section is generated from ``ERRORS``, so a new code shows up
there as soon as it exists. Codes are stable; messages are for humans and may change.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorSpec:
    status: int
    meaning: str
    what_to_do: str


ERRORS: dict[str, ErrorSpec] = {
    "missing_api_key": ErrorSpec(401, "No `Authorization: Bearer <key>` header.", "Send your key."),
    "invalid_api_key": ErrorSpec(
        401,
        "The key is unknown, malformed, revoked or past its rotation window.",
        "Check you are using the current key. Do not retry with the same key.",
    ),
    "insufficient_scope": ErrorSpec(
        403, "The key is valid but lacks the scope this endpoint needs.", "Ask for the scope."
    ),
    "not_found": ErrorSpec(
        404, "No record with that id is visible to you.", "Check the id. Do not retry."
    ),
    "invalid_parameter": ErrorSpec(
        400, "A query parameter is missing, malformed or out of range.", "Fix the request."
    ),
    "invalid_cursor": ErrorSpec(
        400,
        "The cursor was not issued by this API or was modified.",
        "Restart the sync from your last stored cursor or from `updated_since`.",
    ),
    "validation_failed": ErrorSpec(
        422, "The request body does not match the schema.", "Fix the body. See `message`."
    ),
    "idempotency_key_required": ErrorSpec(
        400, "POST requests need an `Idempotency-Key` header.", "Send a unique key per action."
    ),
    "idempotency_key_reused": ErrorSpec(
        409,
        "This `Idempotency-Key` was already used with a different request body.",
        "Use a new key for a new action. Reuse a key only to retry the same request.",
    ),
    "invalid_status_transition": ErrorSpec(
        409,
        "The work order cannot move from its current status to the one sent.",
        "Fetch the work order and check its status.",
    ),
    "rate_limited": ErrorSpec(
        429, "Too many requests for this key.", "Wait for `Retry-After` seconds, then retry."
    ),
    "internal_error": ErrorSpec(
        500, "Unexpected server error.", "Retry with backoff. Report the `request_id`."
    ),
    "service_misconfigured": ErrorSpec(
        503,
        "The API is not configured safely, so it refuses all partner requests.",
        "Retry with backoff. `/healthz` tells the operator what is missing.",
    ),
    "key_store_unavailable": ErrorSpec(
        503, "Keys cannot be checked right now.", "Retry with backoff."
    ),
}


class ApiError(Exception):
    def __init__(self, code: str, message: str | None = None, headers: dict | None = None):
        if code not in ERRORS:
            raise KeyError(f"unregistered error code {code!r}")
        self.code = code
        self.status = ERRORS[code].status
        self.message = message or ERRORS[code].meaning
        self.headers = headers or {}
        super().__init__(f"{code}: {self.message}")
