"""Verify a webhook from the Field Service Partner API. Standard library only; copy freely.

Usage, inside your HTTP handler, with the raw request body (bytes, before any JSON parsing):

    if not verify_signature(SECRET, request.headers["Webhook-Signature"], raw_body):
        return 400
    event = json.loads(raw_body)
    if already_processed(event["id"]):   # deliveries are at least once
        return 200
    process(event)
    return 200
"""

import hashlib
import hmac
import time

TOLERANCE_SECONDS = 300


def verify_signature(secret, header, body, now=None, tolerance=TOLERANCE_SECONDS):
    """True if ``header`` (t=...,v1=...) is a valid, fresh signature of ``body``."""
    if not header:
        return False
    timestamp = None
    signatures = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t" and value.isdigit():
            timestamp = int(value)
        elif name == "v1":
            signatures.append(value)
    if timestamp is None or not signatures:
        return False
    now = time.time() if now is None else now
    if abs(now - timestamp) > tolerance:
        return False  # too old (or from the future): treat as a replay
    signed = str(timestamp).encode() + b"." + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in signatures)
