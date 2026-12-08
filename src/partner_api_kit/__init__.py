"""A reference partner API: read models, per-consumer keys, webhooks and change checks."""

from partner_api_kit.app import create_app
from partner_api_kit.config import Settings

__all__ = ["Settings", "create_app"]
__version__ = "0.1.0"
