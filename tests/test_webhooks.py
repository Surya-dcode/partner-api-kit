import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import select

from partner_api_kit import db, service, webhooks
from partner_api_kit.webhooks import (
    Dispatcher,
    WebhookVerificationError,
    backoff_seconds,
    signature_header,
    verify,
)

SECRET = "pakwh_test"
BODY = b'{"id":"evt_1","type":"work_order.updated"}'
NOW = 1_772_546_760
ROOT = Path(__file__).resolve().parents[1]


def test_signature_round_trip():
    verify(SECRET, signature_header(SECRET, NOW, BODY), BODY, now=NOW)


@pytest.mark.parametrize(
    "header, body, now, reason",
    [
        (signature_header(SECRET, NOW, BODY), BODY + b" ", NOW, "mismatch"),
        (signature_header("pakwh_other", NOW, BODY), BODY, NOW, "mismatch"),
        (signature_header(SECRET, NOW, BODY), BODY, NOW + 301, "replay window"),
        (signature_header(SECRET, NOW + 301, BODY), BODY, NOW, "replay window"),
        (f"t={NOW}", BODY, NOW, "malformed"),
        ("v1=abc", BODY, NOW, "malformed"),
        ("", BODY, NOW, "missing"),
    ],
)
def test_bad_signatures_and_replays_are_rejected(header, body, now, reason):
    with pytest.raises(WebhookVerificationError, match=reason):
        verify(SECRET, header, body, now=now)


def test_signature_at_the_edge_of_the_window_is_accepted():
    verify(SECRET, signature_header(SECRET, NOW, BODY), BODY, now=NOW + 300)


def test_any_of_several_v1_signatures_may_match():
    good = signature_header(SECRET, NOW, BODY).split(",")[1]
    verify(SECRET, f"t={NOW},v1={'0' * 64},{good}", BODY, now=NOW)


def test_python_receiver_snippet_agrees_with_the_signer():
    from examples.receivers.verify_webhook import verify_signature

    header = signature_header(SECRET, NOW, BODY)
    assert verify_signature(SECRET, header, BODY, now=NOW)
    assert not verify_signature(SECRET, header, BODY + b"x", now=NOW)
    assert not verify_signature(SECRET, header, BODY, now=NOW + 301)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_receiver_snippet_agrees_with_the_signer():
    script = ROOT / "examples" / "receivers" / "verify_webhook.js"
    header = signature_header(SECRET, NOW, BODY)
    cases = [(BODY, NOW, "true"), (BODY + b"x", NOW, "false"), (BODY, NOW + 301, "false")]
    for body, now, expected in cases:
        payload = {"secret": SECRET, "header": header, "body": body.decode(), "now": now}
        out = subprocess.run(
            ["node", str(script)], input=json.dumps(payload), capture_output=True, text=True,
            check=True,
        )  # fmt: skip
        assert out.stdout == expected


def _outbox(demo):
    with demo.ctx.sessions() as s:
        return s.scalars(select(db.OutboxMessage).order_by(db.OutboxMessage.id)).all()


def _change(demo, **fields):
    with demo.ctx.sessions.begin() as s:
        service.update_work_order(s, demo.clock, demo.ctx.ids, demo.work_order_ids[0], **fields)


def test_event_is_written_in_the_same_transaction_as_the_change(demo):
    assert _outbox(demo) == []
    with pytest.raises(RuntimeError), demo.ctx.sessions.begin() as s:
        service.update_work_order(s, demo.clock, demo.ctx.ids, demo.work_order_ids[0], priority=1)
        raise RuntimeError("crash before commit")
    assert _outbox(demo) == []
    _change(demo, priority=1)
    [message] = _outbox(demo)
    body = json.loads(message.body)
    assert body["type"] == "work_order.updated"
    assert body["data"]["priority"] == "low"
    assert message.event_id == body["id"]


class Receiver:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, headers, body):
        self.calls.append((headers, body))
        status = self.statuses.pop(0) if self.statuses else 200
        if isinstance(status, Exception):
            raise status
        return status


def test_retries_back_off_with_jitter_and_keep_the_event_id(demo):
    _change(demo, priority=1)
    receiver = Receiver([500, ConnectionError("refused"), 503, 200])
    dispatcher = Dispatcher(demo.ctx.sessions, demo.clock, receiver, rng=random.Random(3))
    expected_rng = random.Random(3)

    assert dispatcher.run_once().retried == 1
    for attempt in (1, 2, 3):
        [message] = _outbox(demo)
        delay = (message.next_attempt_at - demo.clock.now()).total_seconds()
        assert delay == pytest.approx(backoff_seconds(attempt, 10, 3600, expected_rng))
        lo, hi = 10 * 2 ** (attempt - 1) / 2, 10 * 2 ** (attempt - 1)
        assert lo <= delay <= hi
        # Not sent again before it is due.
        demo.clock.advance(seconds=delay - 0.5)
        assert dispatcher.run_once().__dict__ == {"delivered": 0, "retried": 0, "dead": 0}
        demo.clock.advance(seconds=0.5)
        stats = dispatcher.run_once()
        assert (stats.delivered, stats.retried) == ((1, 0) if attempt == 3 else (0, 1))

    [message] = _outbox(demo)
    assert (message.status, message.attempts, message.last_error) == ("delivered", 4, None)
    event_ids = {h[webhooks.EVENT_ID_HEADER] for h, _ in receiver.calls}
    bodies = {b for _, b in receiver.calls}
    assert len(receiver.calls) == 4 and len(event_ids) == 1 and len(bodies) == 1


def test_each_attempt_is_signed_with_its_own_timestamp(demo):
    _change(demo, priority=1)
    receiver = Receiver([500, 200])
    dispatcher = Dispatcher(demo.ctx.sessions, demo.clock, receiver)
    dispatcher.run_once()
    demo.clock.advance(hours=1)
    dispatcher.run_once()
    for headers, body in receiver.calls:
        t = int(headers[webhooks.SIGNATURE_HEADER].split(",")[0][2:])
        verify(demo.webhook_secret, headers[webhooks.SIGNATURE_HEADER], body, now=t)
    stamps = [h[webhooks.SIGNATURE_HEADER].split(",")[0] for h, _ in receiver.calls]
    assert stamps[0] != stamps[1]


def test_dead_letter_after_max_attempts_then_redrive(demo):
    _change(demo, priority=1)
    receiver = Receiver([500] * 5)
    dispatcher = Dispatcher(demo.ctx.sessions, demo.clock, receiver, max_attempts=5)
    for _ in range(5):
        dispatcher.run_once()
        demo.clock.advance(hours=2)
    [message] = _outbox(demo)
    assert (message.status, message.attempts, message.last_error) == ("dead", 5, "HTTP 500")
    demo.clock.advance(days=1)
    assert dispatcher.run_once().__dict__ == {"delivered": 0, "retried": 0, "dead": 0}
    assert webhooks.redrive(demo.ctx.sessions, demo.clock, message.event_id) == 1
    assert dispatcher.run_once().delivered == 1
    assert len(receiver.calls) == 6


def test_backoff_is_capped():
    rng = random.Random(0)
    delays = [backoff_seconds(n, 10, 60, rng) for n in range(1, 12)]
    assert max(delays) <= 60
    assert all(30 <= d <= 60 for d in delays[3:])


def test_a_claimed_message_is_skipped_by_a_second_dispatcher(demo):
    _change(demo, priority=1)
    [message] = _outbox(demo)
    first = Dispatcher(demo.ctx.sessions, demo.clock, Receiver([]))
    assert first._claim(message.id, message.next_attempt_at) is True
    assert first._claim(message.id, message.next_attempt_at) is False
    second = Dispatcher(demo.ctx.sessions, demo.clock, Receiver([]))
    assert second.run_once().__dict__ == {"delivered": 0, "retried": 0, "dead": 0}
    demo.clock.advance(seconds=61)  # lease expired: the dispatcher that claimed it died
    assert second.run_once().delivered == 1


def test_endpoints_only_get_events_they_subscribed_to(demo):
    webhooks.add_endpoint(
        demo.ctx.sessions, demo.ctx.ids, demo.clock, "other", "https://x.example", ["other.event"]
    )
    _change(demo, priority=1)
    assert len(_outbox(demo)) == 1


def test_delays_never_shrink_from_one_attempt_to_the_next():
    # Until the cap, attempt n waits between d/2 and d, and d/2 is the previous upper bound.
    for seed in range(50):
        rng = random.Random(seed)
        delays = [backoff_seconds(n, 10, 3600, rng) for n in range(1, 10)]  # 10 * 2^8 < cap
        assert delays == sorted(delays)


def test_every_stated_replay_window_is_the_same_number():
    import re

    from examples.receivers import verify_webhook

    js = (ROOT / "examples" / "receivers" / "verify_webhook.js").read_text()
    js_value = int(re.search(r"const TOLERANCE_SECONDS = (\d+);", js).group(1))
    doc = (ROOT / "docs" / "HANDOFF.md").read_text()
    doc_value = int(re.search(r"more than (\d+) seconds from your clock", doc).group(1))
    assert webhooks.DEFAULT_TOLERANCE == verify_webhook.TOLERANCE_SECONDS == js_value == doc_value
