"""The fake partner's day, run against the deterministic demo app.

Used three ways: ``scripts/record_contracts.py`` records its traffic as the partner's
contract, ``tests/test_end_to_end.py`` checks the outcome, and ``python -m
examples.fake_partner.scenario`` prints what happens.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="Using `httpx` with")
    from fastapi.testclient import TestClient

from examples.fake_partner.client import PartnerIntegration
from partner_api_kit.demo import PROVIDER_STATES, Demo, build_demo

STATUS_KEY = "5b8f0c3e-2d41-4a7e-9f60-8c1d2e3f4a5b"


def run(
    demo: Demo | None = None,
    hooks: list | None = None,
    on_state: Callable[[str], None] | None = None,
) -> tuple[Demo, PartnerIntegration]:
    demo = demo or build_demo()
    http = TestClient(demo.app)
    if hooks:
        http.event_hooks = {"request": [], "response": hooks}
    partner = PartnerIntegration(http, demo.partner_key.token, demo.webhook_secret)

    def given(state: str) -> None:
        PROVIDER_STATES[state](demo)
        if on_state:
            on_state(state)

    partner.sync(page_size=2)  # first full sync: 5 work orders over 3 pages
    given("cooler job reassigned")
    partner.sync(page_size=2)  # only the reassigned one comes back

    given("visit day")
    wo = demo.work_order_ids[0]
    partner.report_status(wo, "in_progress", "2026-03-03T14:04:30Z", idempotency_key=STATUS_KEY)
    # The partner's HTTP call timed out on their side, so they send it again.
    partner.report_status(wo, "in_progress", "2026-03-03T14:04:30Z", idempotency_key=STATUS_KEY)
    partner.sync(page_size=2)
    http.get(f"/v1/sites/{demo.site_ids[0]}", headers=partner.headers)
    return demo, partner


if __name__ == "__main__":
    _, partner = run()
    print("\n".join(partner.log))
    print(f"local copy: {len(partner.work_orders)} work orders")
