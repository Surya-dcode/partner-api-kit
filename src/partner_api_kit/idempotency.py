"""Idempotency keys for POST requests.

The first request with a key runs, and its successful response is stored in the same
transaction as the change it made. A later request with the same key and the same body
gets the stored response back without running again. The same key with a different body
is a client bug and gets 409 ``idempotency_key_reused``.

Two requests with the same key at the same moment: the second one's insert waits on the
unique index until the first commits, then fails, and it replays the stored response.
Error responses are not stored, and the transaction that produced them is rolled back,
so retrying after an error runs the request again.

A key is remembered for ``ttl`` (24 hours by default). An older record counts as absent:
it is deleted in the same transaction that inserts the new one, so two requests reusing
an expired key at once still run only once.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from partner_api_kit.db import IdempotencyRecord
from partner_api_kit.errors import ApiError


@dataclass
class StoredResponse:
    status: int
    body: dict
    replayed: bool


def request_hash(method: str, path: str, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{method} {path}\n{canonical}".encode()).hexdigest()


def _find(session: Session, consumer: str, key: str) -> IdempotencyRecord | None:
    return session.scalars(
        select(IdempotencyRecord).where(
            IdempotencyRecord.consumer == consumer, IdempotencyRecord.key == key
        )
    ).first()


def _replay(record: IdempotencyRecord, fingerprint: str) -> StoredResponse:
    if record.request_hash != fingerprint:
        raise ApiError("idempotency_key_reused")
    return StoredResponse(record.response_status, json.loads(record.response_body), True)


def run(
    sessions: sessionmaker,
    consumer: str,
    key: str,
    fingerprint: str,
    now: datetime,
    action: Callable[[Session], tuple[int, dict]],
    ttl: timedelta = timedelta(hours=24),
) -> StoredResponse:
    cutoff = now - ttl
    with sessions() as session:
        existing = _find(session, consumer, key)
        if existing is not None and existing.created_at > cutoff:
            return _replay(existing, fingerprint)
    try:
        with sessions.begin() as session:
            session.execute(
                delete(IdempotencyRecord).where(
                    IdempotencyRecord.consumer == consumer,
                    IdempotencyRecord.key == key,
                    IdempotencyRecord.created_at <= cutoff,
                )
            )
            record = IdempotencyRecord(
                consumer=consumer,
                key=key,
                request_hash=fingerprint,
                response_status=0,
                response_body="",
                created_at=now,
            )
            session.add(record)
            session.flush()
            status, body = action(session)
            record.response_status = status
            record.response_body = json.dumps(body, separators=(",", ":"))
    except IntegrityError:
        with sessions() as session:
            existing = _find(session, consumer, key)
        if existing is None:
            raise
        return _replay(existing, fingerprint)
    return StoredResponse(status, body, False)
