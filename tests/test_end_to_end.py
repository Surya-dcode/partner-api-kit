"""The fake partner against the API, with webhooks over real HTTP on localhost."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from examples.fake_partner import scenario
from examples.fake_partner.client import PartnerIntegration
from partner_api_kit import db
from partner_api_kit.demo import build_demo, reassign_cooler_job
from partner_api_kit.webhooks import Dispatcher, HttpTransport, signature_header


@pytest.fixture
def receiver():
    """A local HTTP server that hands each POST to ``state['partner'].handle_webhook``."""
    state = {"partner": None, "now": None, "fail_next": 0, "statuses": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if state["fail_next"]:
                state["fail_next"] -= 1
                status = 503
            else:
                status = state["partner"].handle_webhook(dict(self.headers), body, state["now"]())
            state["statuses"].append(status)
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/webhooks"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def _api_state(client, partner):
    body = client.get("/v1/work_orders", params={"limit": 200}, headers=partner.headers).json()
    return {r["id"]: r for r in body["data"]}


def test_partner_stays_in_sync_through_webhooks_retries_and_duplicates(receiver):
    demo = build_demo()
    with demo.ctx.sessions.begin() as s:
        s.execute(update(db.WebhookEndpoint).values(url=receiver["url"]))
    client = TestClient(demo.app)
    partner = PartnerIntegration(client, demo.partner_key.token, demo.webhook_secret)
    receiver["partner"] = partner
    receiver["now"] = lambda: demo.clock.now().timestamp()
    dispatcher = Dispatcher(demo.ctx.sessions, demo.clock, HttpTransport(timeout=5))

    assert partner.sync(page_size=2) == 5
    reassign_cooler_job(demo)

    # The partner's endpoint is down for the first attempt.
    receiver["fail_next"] = 1
    assert dispatcher.run_once().retried == 1
    assert partner.work_orders[demo.work_order_ids[2]]["technician_id"] is None
    demo.clock.advance(seconds=10)
    assert dispatcher.run_once().delivered == 1
    assert partner.work_orders[demo.work_order_ids[2]]["technician_id"] is not None

    # A partner-side write comes back as an event too.
    demo.clock.advance(minutes=1)
    r = partner.report_status(demo.work_order_ids[0], "in_progress", "2026-03-02T13:50:00Z")
    assert r.status_code == 201
    assert dispatcher.run_once().delivered == 1
    assert partner.work_orders[demo.work_order_ids[0]]["status"] == "in_progress"

    # A duplicate delivery and a forged one.
    with demo.ctx.sessions() as s:
        last = s.query(db.OutboxMessage).order_by(db.OutboxMessage.id.desc()).first()
    transport = HttpTransport(timeout=5)

    t = int(demo.clock.now().timestamp())
    good = {"Webhook-Signature": signature_header(demo.webhook_secret, t, last.body.encode())}
    forged = {"Webhook-Signature": signature_header("pakwh_wrong", t, last.body.encode())}
    assert transport(receiver["url"], good, last.body.encode()) == 200
    assert transport(receiver["url"], forged, last.body.encode()) == 400
    assert receiver["statuses"] == [503, 200, 200, 200, 400]
    assert any("duplicate" in line for line in partner.log)
    assert len(partner.seen_events) == 2

    # Nothing left to pull, and the local copy equals the API.
    assert partner.sync() == 2  # the two changes, seen again through the cursor
    assert partner.work_orders == _api_state(client, partner)


def test_scenario_script_ends_with_a_full_copy():
    demo, partner = scenario.run()
    assert partner.log == [
        "sync: 5 records in 3 pages",
        "sync: 1 records in 1 pages",
        "sync: 1 records in 1 pages",
    ]
    assert partner.work_orders == _api_state(TestClient(demo.app), partner)
