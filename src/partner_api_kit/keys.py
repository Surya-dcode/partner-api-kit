"""Per-consumer API keys.

A key looks like ``pak_<key id>_<secret>``. The key id is public and indexed; it is how
the key is found and how logs, rotation and revocation refer to it. The secret is 32
random bytes and is shown once, when the key is issued.

Only ``HMAC-SHA256(pepper, secret)`` is stored. The pepper lives in the environment, not
the database, so a leaked database dump is not enough to check guesses against. A slow
password hash such as argon2 is not needed here: it protects low-entropy secrets that
people choose, while these secrets are 256 random bits that nobody can enumerate, and a
slow hash would add tens of milliseconds to every request.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from partner_api_kit.clock import Clock
from partner_api_kit.db import ApiKey
from partner_api_kit.ids import _ALPHABET, IdFactory

TOKEN_PREFIX = "pak"
KEY_ID_LENGTH = 16

SCOPES: dict[str, str] = {
    "read:work_orders": "List and fetch work orders.",
    "read:sites": "Fetch sites.",
    "write:status": "Report work order status changes.",
}


class KeyStoreUnavailable(Exception):
    """The key table could not be read. Callers must refuse the request."""


@dataclass(frozen=True)
class Principal:
    key_id: str
    consumer: str
    scopes: frozenset[str]
    rate_limit_per_minute: int


@dataclass(frozen=True)
class IssuedKey:
    key_id: str
    token: str
    consumer: str
    scopes: tuple[str, ...]
    rate_limit_per_minute: int
    expires_at: datetime | None


def hash_secret(pepper: bytes, secret: str) -> str:
    return hmac.new(pepper, secret.encode(), hashlib.sha256).hexdigest()


def parse_token(token: str) -> tuple[str, str] | None:
    """Split a token into (key_id, secret). Returns None if it is not shaped like a key."""
    head, sep, rest = token.partition("_")
    if head != TOKEN_PREFIX or not sep:
        return None
    body, sep, secret = rest.partition("_")
    if not sep or len(body) != KEY_ID_LENGTH or any(c not in _ALPHABET for c in body):
        return None
    if len(secret) < 32 or len(secret) > 128:
        return None
    return f"{TOKEN_PREFIX}_{body}", secret


class KeyStore:
    def __init__(
        self,
        session_factory: sessionmaker,
        pepper: bytes,
        clock: Clock,
        ids: IdFactory,
        last_used_resolution: timedelta = timedelta(minutes=1),
    ) -> None:
        self._sessions = session_factory
        self._pepper = pepper
        self._clock = clock
        self._ids = ids
        self._last_used_resolution = last_used_resolution
        self._dummy_hash = hash_secret(pepper, "x" * 43)

    def create(
        self,
        consumer: str,
        scopes: list[str] | tuple[str, ...],
        rate_limit_per_minute: int = 120,
        expires_at: datetime | None = None,
    ) -> IssuedKey:
        unknown = sorted(set(scopes) - SCOPES.keys())
        if unknown:
            raise ValueError(f"unknown scopes: {', '.join(unknown)}")
        if rate_limit_per_minute < 1:
            raise ValueError("rate_limit_per_minute must be at least 1")
        key_id = self._ids.new(TOKEN_PREFIX, KEY_ID_LENGTH)
        secret = self._ids.token(32)
        with self._sessions.begin() as session:
            session.add(
                ApiKey(
                    key_id=key_id,
                    consumer=consumer,
                    secret_hash=hash_secret(self._pepper, secret),
                    scopes=sorted(set(scopes)),
                    rate_limit_per_minute=rate_limit_per_minute,
                    created_at=self._clock.now(),
                    expires_at=expires_at,
                )
            )
        return IssuedKey(
            key_id=key_id,
            token=f"{key_id}_{secret}",
            consumer=consumer,
            scopes=tuple(sorted(set(scopes))),
            rate_limit_per_minute=rate_limit_per_minute,
            expires_at=expires_at,
        )

    def verify(self, token: str) -> Principal | None:
        """Return who the token belongs to, or None. Raises KeyStoreUnavailable on DB errors."""
        parsed = parse_token(token)
        if parsed is None:
            return None
        key_id, secret = parsed
        try:
            with self._sessions() as session:
                row = session.scalars(select(ApiKey).where(ApiKey.key_id == key_id)).first()
                if row is not None:
                    session.expunge(row)
        except SQLAlchemyError as exc:
            raise KeyStoreUnavailable(str(exc)) from exc

        # Compare even when the key id is unknown, so timing does not reveal which ids exist.
        expected = row.secret_hash if row is not None else self._dummy_hash
        matches = hmac.compare_digest(expected, hash_secret(self._pepper, secret))
        if row is None or not matches:
            return None
        now = self._clock.now()
        if row.revoked_at is not None and row.revoked_at <= now:
            return None
        if row.expires_at is not None and row.expires_at <= now:
            return None
        self._touch(row, now)
        return Principal(
            key_id=row.key_id,
            consumer=row.consumer,
            scopes=frozenset(row.scopes),
            rate_limit_per_minute=row.rate_limit_per_minute,
        )

    def _touch(self, row: ApiKey, now: datetime) -> None:
        """Record last use, at most once per resolution window, so reads stay cheap."""
        if row.last_used_at is not None and now - row.last_used_at < self._last_used_resolution:
            return
        try:
            with self._sessions.begin() as session:
                session.get(ApiKey, row.id).last_used_at = now
        except SQLAlchemyError:
            pass  # bookkeeping only; the auth decision is already made

    def rotate(self, key_id: str, overlap: timedelta = timedelta(hours=24)) -> IssuedKey:
        """Issue a replacement key. The old one keeps working until ``now + overlap``."""
        with self._sessions() as session:
            old = session.scalars(select(ApiKey).where(ApiKey.key_id == key_id)).one()
            if old.revoked_at is not None:
                raise ValueError(f"{key_id} is revoked")
            consumer, scopes, limit = old.consumer, list(old.scopes), old.rate_limit_per_minute
        new = self.create(consumer, scopes, limit)
        cutoff = self._clock.now() + overlap
        with self._sessions.begin() as session:
            old = session.scalars(select(ApiKey).where(ApiKey.key_id == key_id)).one()
            if old.expires_at is None or old.expires_at > cutoff:
                old.expires_at = cutoff
            old.replaced_by = new.key_id
        return new

    def revoke(self, key_id: str) -> None:
        """Stop accepting the key immediately. Verification reads the table on every request."""
        with self._sessions.begin() as session:
            row = session.scalars(select(ApiKey).where(ApiKey.key_id == key_id)).one()
            if row.revoked_at is None:
                row.revoked_at = self._clock.now()

    def list(self, consumer: str | None = None) -> list[ApiKey]:
        with self._sessions() as session:
            query = select(ApiKey).order_by(ApiKey.created_at, ApiKey.id)
            if consumer:
                query = query.where(ApiKey.consumer == consumer)
            rows = list(session.scalars(query))
            session.expunge_all()
            return rows
