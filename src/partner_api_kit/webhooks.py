"""Outgoing webhooks: signing, the outbox, and the dispatcher.

Delivery is at least once. A change and its outbox rows are written in one transaction,
so an event is never lost because the process died between the two. The dispatcher sends
each row until the receiver answers 2xx, backing off between attempts, and gives up
(``status = 'dead'``) after ``max_attempts``. A receiver can therefore see the same event
more than once and must dedupe on the event id, which stays the same across retries.

Each attempt is signed at send time:

    Webhook-Event-Id: evt_...
    Webhook-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>

Receivers reject a timestamp more than five minutes from their own clock, so a captured
request cannot be replayed later. Because the timestamp is taken per attempt, a retry
sent hours after the event was created still verifies.
"""

from __future__ import annotations

import hashlib
import hmac
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from partner_api_kit.clock import Clock
from partner_api_kit.db import OutboxMessage, WebhookEndpoint
from partner_api_kit.ids import IdFactory
from partner_api_kit.public.v1 import WebhookEventV1

SIGNATURE_HEADER = "Webhook-Signature"
EVENT_ID_HEADER = "Webhook-Event-Id"
# The replay window. The handoff doc and the example receivers state the same value;
# tests/test_webhooks.py checks that they agree.
DEFAULT_TOLERANCE = 300

Transport = Callable[[str, dict[str, str], bytes], int]


class WebhookVerificationError(Exception):
    pass


def sign(secret: str, timestamp: int, body: bytes) -> str:
    message = str(timestamp).encode() + b"." + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, timestamp: int, body: bytes) -> str:
    return f"t={timestamp},v1={sign(secret, timestamp, body)}"


def verify(
    secret: str, header: str | None, body: bytes, now: int, tolerance: int = DEFAULT_TOLERANCE
) -> None:
    """Raise WebhookVerificationError unless ``header`` is a fresh, valid signature of ``body``."""
    if not header:
        raise WebhookVerificationError("missing signature header")
    timestamp = None
    candidates = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t" and value.isdigit():
            timestamp = int(value)
        elif name == "v1":
            candidates.append(value)
    if timestamp is None or not candidates:
        raise WebhookVerificationError("malformed signature header")
    if abs(now - timestamp) > tolerance:
        raise WebhookVerificationError("timestamp outside the replay window")
    expected = sign(secret, timestamp, body)
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        raise WebhookVerificationError("signature mismatch")


def add_endpoint(
    sessions: sessionmaker,
    ids: IdFactory,
    clock: Clock,
    consumer: str,
    url: str,
    event_types: list[str],
) -> tuple[str, str]:
    """Register a receiver. Returns (endpoint id, signing secret). Show the secret once."""
    secret = "pakwh_" + ids.token(24)
    public_id = ids.new("we")
    with sessions.begin() as session:
        session.add(
            WebhookEndpoint(
                public_id=public_id,
                consumer=consumer,
                url=url,
                secret=secret,
                event_types=sorted(event_types),
                created_at=clock.now(),
            )
        )
    return public_id, secret


def enqueue(
    session: Session, ids: IdFactory, now: datetime, event_type: str, data: BaseModel
) -> str | None:
    """Add one outbox row per subscribed endpoint, inside the caller's transaction."""
    endpoints = session.scalars(
        select(WebhookEndpoint).where(WebhookEndpoint.active.is_(True)).order_by(WebhookEndpoint.id)
    ).all()
    targets = [e for e in endpoints if event_type in e.event_types]
    if not targets:
        return None
    event_id = ids.new("evt")
    body = WebhookEventV1(id=event_id, type=event_type, created_at=now, data=data)
    payload = body.model_dump_json()
    for endpoint in targets:
        session.add(
            OutboxMessage(
                event_id=event_id,
                endpoint_id=endpoint.id,
                event_type=event_type,
                body=payload,
                status="pending",
                attempts=0,
                next_attempt_at=now,
                created_at=now,
            )
        )
    return event_id


def backoff_seconds(attempt: int, base: float, cap: float, rng: random.Random) -> float:
    """Exponential backoff with jitter: a random delay between d/2 and d, d = base * 2^(n-1)."""
    d = min(cap, base * 2 ** (attempt - 1))
    return d / 2 + rng.uniform(0, d / 2)


@dataclass
class DispatchStats:
    delivered: int = 0
    retried: int = 0
    dead: int = 0


class HttpTransport:
    def __init__(self, timeout: float = 10.0) -> None:
        self._client = httpx.Client(timeout=timeout, follow_redirects=False)

    def __call__(self, url: str, headers: dict[str, str], body: bytes) -> int:
        return self._client.post(url, headers=headers, content=body).status_code


class Dispatcher:
    def __init__(
        self,
        sessions: sessionmaker,
        clock: Clock,
        transport: Transport,
        *,
        max_attempts: int = 8,
        backoff_base: float = 10.0,
        backoff_cap: float = 3600.0,
        lease_seconds: float = 60.0,
        batch_size: int = 50,
        rng: random.Random | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._transport = transport
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._lease = timedelta(seconds=lease_seconds)
        self._batch = batch_size
        self._rng = rng or random.Random()

    def run_once(self) -> DispatchStats:
        """Send every message that is due now. Returns what happened."""
        stats = DispatchStats()
        now = self._clock.now()
        with self._sessions() as session:
            due = session.execute(
                select(OutboxMessage.id, OutboxMessage.next_attempt_at)
                .where(OutboxMessage.status == "pending", OutboxMessage.next_attempt_at <= now)
                .order_by(OutboxMessage.next_attempt_at, OutboxMessage.id)
                .limit(self._batch)
            ).all()
        for message_id, due_at in due:
            outcome = self._deliver(message_id, due_at)
            if outcome:
                setattr(stats, outcome, getattr(stats, outcome) + 1)
        return stats

    def _claim(self, message_id: int, due_at: datetime) -> bool:
        """Push next_attempt_at forward so a second dispatcher skips this row meanwhile."""
        with self._sessions.begin() as session:
            result = session.execute(
                update(OutboxMessage)
                .where(
                    OutboxMessage.id == message_id,
                    OutboxMessage.status == "pending",
                    OutboxMessage.next_attempt_at == due_at,
                )
                .values(next_attempt_at=self._clock.now() + self._lease)
            )
            return result.rowcount == 1

    def _deliver(self, message_id: int, due_at: datetime) -> str | None:
        if not self._claim(message_id, due_at):
            return None
        with self._sessions() as session:
            message = session.get(OutboxMessage, message_id)
            endpoint = session.get(WebhookEndpoint, message.endpoint_id)
            url, secret, active = endpoint.url, endpoint.secret, endpoint.active
            event_id, body = message.event_id, message.body.encode()

        error = None
        status = None
        if active:
            timestamp = int(self._clock.now().timestamp())
            headers = {
                "Content-Type": "application/json",
                EVENT_ID_HEADER: event_id,
                SIGNATURE_HEADER: signature_header(secret, timestamp, body),
            }
            try:
                status = self._transport(url, headers, body)
            except Exception as exc:  # network errors, timeouts: all retried
                error = f"{type(exc).__name__}: {exc}"
            else:
                if not 200 <= status < 300:
                    error = f"HTTP {status}"
        else:
            error = "endpoint disabled"

        now = self._clock.now()
        with self._sessions.begin() as session:
            message = session.get(OutboxMessage, message_id)
            message.attempts += 1
            if error is None:
                message.status = "delivered"
                message.delivered_at = now
                message.last_error = None
                return "delivered"
            message.last_error = error
            if message.attempts >= self.max_attempts or not active:
                message.status = "dead"
                return "dead"
            delay = backoff_seconds(
                message.attempts, self.backoff_base, self.backoff_cap, self._rng
            )
            message.next_attempt_at = now + timedelta(seconds=delay)
            return "retried"


def redrive(sessions: sessionmaker, clock: Clock, event_id: str) -> int:
    """Put an event's dead-lettered messages back in the queue. Returns how many."""
    with sessions.begin() as session:
        result = session.execute(
            update(OutboxMessage)
            .where(OutboxMessage.event_id == event_id, OutboxMessage.status == "dead")
            .values(status="pending", attempts=0, next_attempt_at=clock.now())
        )
        return result.rowcount
