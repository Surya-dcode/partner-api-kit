"""Public identifiers.

Partners only ever see ids like ``wo_7mq3k2x9d4hv8f1c``. They are random, stored in a
``public_id`` column, and never derived from the row id, so re-creating a row, merging
databases or moving to another primary-key scheme does not change what a partner stored.
"""

from __future__ import annotations

import random
import secrets

_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"  # Crockford base32, lower case


class IdFactory:
    """Makes prefixed random ids. Pass a seeded ``random.Random`` only for demos and tests."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng

    def _choice(self) -> str:
        if self._rng is None:
            return secrets.choice(_ALPHABET)
        return self._rng.choice(_ALPHABET)

    def new(self, prefix: str, length: int = 16) -> str:
        return f"{prefix}_{''.join(self._choice() for _ in range(length))}"

    def token(self, nbytes: int = 32) -> str:
        """A url-safe secret. Uses ``secrets`` unless the factory was seeded."""
        if self._rng is None:
            return secrets.token_urlsafe(nbytes)
        return "".join(self._rng.choice(_ALPHABET) for _ in range(nbytes + nbytes // 2))
