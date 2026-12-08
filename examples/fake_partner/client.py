"""A fake partner integration: the scheduling system on the other side of the API.

It keeps a local copy of work orders, pulls changes with cursor sync, accepts webhooks
(verifying signatures and dropping duplicates), and reports status changes with
idempotency keys. It only uses the public API and the receiver snippet, which is what a
real partner would have.
"""

from __future__ import annotations

import json
import time
import uuid

import httpx

from examples.receivers.verify_webhook import verify_signature


class PartnerIntegration:
    def __init__(self, http: httpx.Client, api_key: str, webhook_secret: str) -> None:
        self.http = http
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.webhook_secret = webhook_secret
        self.work_orders: dict[str, dict] = {}
        self.cursor: str | None = None
        self.seen_events: set[str] = set()
        self.log: list[str] = []

    # Pull ----------------------------------------------------------------------------

    def sync(self, page_size: int = 50) -> int:
        """Fetch everything changed since the last sync. Returns how many records arrived."""
        received = 0
        pages = 0
        while True:
            params: dict = {"limit": page_size}
            if self.cursor:
                params["cursor"] = self.cursor
            response = self.http.get("/v1/work_orders", params=params, headers=self.headers)
            response.raise_for_status()
            page = response.json()
            for record in page["data"]:
                self._upsert(record)
            received += len(page["data"])
            pages += 1
            self.cursor = page["next_cursor"]  # stored even when the page is empty
            if not page["has_more"]:
                break
        self.log.append(f"sync: {received} records in {pages} pages")
        return received

    def _upsert(self, record: dict) -> None:
        current = self.work_orders.get(record["id"])
        # A webhook and a sync page can arrive in either order; keep the newer one.
        if current is None or record["updated_at"] >= current["updated_at"]:
            self.work_orders[record["id"]] = record

    # Push from the API -----------------------------------------------------------------

    def handle_webhook(self, headers: dict, body: bytes, now: float | None = None) -> int:
        """Return the HTTP status the receiver would answer with."""
        lowered = {k.lower(): v for k, v in headers.items()}
        if not verify_signature(self.webhook_secret, lowered.get("webhook-signature"), body, now):
            self.log.append("webhook: rejected bad signature")
            return 400
        event = json.loads(body)
        if event["id"] in self.seen_events:
            self.log.append(f"webhook: duplicate {event['id']} ignored")
            return 200
        self.seen_events.add(event["id"])
        if event["type"] == "work_order.updated":
            self._upsert(event["data"])
        self.log.append(f"webhook: applied {event['id']}")
        return 200

    # Write -----------------------------------------------------------------------------

    def report_status(
        self,
        work_order_id: str,
        status: str,
        occurred_at: str,
        note: str | None = None,
        idempotency_key: str | None = None,
        attempts: int = 3,
    ) -> httpx.Response:
        """POST a status change, retrying network errors and 5xx with the same key."""
        key = idempotency_key or str(uuid.uuid4())
        body = {"status": status, "occurred_at": occurred_at}
        if note is not None:
            body["note"] = note
        url = f"/v1/work_orders/{work_order_id}/status_updates"
        for attempt in range(1, attempts + 1):
            try:
                response = self.http.post(
                    url, json=body, headers={**self.headers, "Idempotency-Key": key}
                )
            except httpx.TransportError:
                if attempt == attempts:
                    raise
            else:
                if response.status_code < 500 or attempt == attempts:
                    return response
            time.sleep(0.05 * attempt)
        raise RuntimeError("unreachable")
