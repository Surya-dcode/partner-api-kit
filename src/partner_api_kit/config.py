"""Settings, read from the environment.

The default mode is ``production``. In production mode a missing database URL or key
pepper does not fall back to anything: the app starts, reports what is missing on
``/healthz``, and answers every partner request with 503. Development mode has to be
asked for with ``PAK_ENV=development``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

DEV_PEPPER = "development-only-pepper-never-use-in-production"
MIN_PEPPER_LENGTH = 32


@dataclass(frozen=True)
class Settings:
    env: str = "production"
    database_url: str | None = None
    key_pepper: str | None = None
    webhook_max_attempts: int = 8
    webhook_backoff_base: float = 10.0
    webhook_backoff_cap: float = 3600.0
    webhook_timeout: float = 10.0
    idempotency_ttl_hours: int = 24

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        return cls(
            env=env.get("PAK_ENV", "production").strip().lower(),
            database_url=env.get("PAK_DATABASE_URL") or None,
            key_pepper=env.get("PAK_KEY_PEPPER") or None,
        )

    @property
    def is_production(self) -> bool:
        return self.env != "development"

    def problems(self) -> list[str]:
        """What stops the app from serving partners safely. Empty means ready."""
        found: list[str] = []
        if self.env not in ("production", "development"):
            found.append(f"PAK_ENV must be 'production' or 'development', got {self.env!r}")
        if self.is_production:
            if not self.database_url:
                found.append("PAK_DATABASE_URL is not set")
            if not self.key_pepper:
                found.append("PAK_KEY_PEPPER is not set")
            elif len(self.key_pepper) < MIN_PEPPER_LENGTH:
                found.append(f"PAK_KEY_PEPPER is shorter than {MIN_PEPPER_LENGTH} characters")
            elif self.key_pepper == DEV_PEPPER:
                found.append("PAK_KEY_PEPPER is the development pepper")
        return found

    def effective_database_url(self) -> str:
        return self.database_url or "sqlite:///partner_api_dev.db"

    def effective_pepper(self) -> bytes | None:
        if self.key_pepper:
            return self.key_pepper.encode()
        if not self.is_production:
            return DEV_PEPPER.encode()
        return None
