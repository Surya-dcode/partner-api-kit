import hashlib
import hmac
from datetime import timedelta

import pytest
from sqlalchemy import select

from partner_api_kit import keys as keys_module
from partner_api_kit.db import ApiKey
from partner_api_kit.keys import KeyStore, hash_secret, parse_token


def _row(demo, key_id):
    with demo.ctx.sessions() as s:
        return s.scalars(select(ApiKey).where(ApiKey.key_id == key_id)).one()


def test_only_a_peppered_hash_of_the_secret_is_stored(demo):
    issued = demo.ctx.keys.create("acme", ["read:work_orders"])
    key_id, secret = parse_token(issued.token)
    row = _row(demo, key_id)
    assert secret not in row.secret_hash
    assert row.secret_hash != hashlib.sha256(secret.encode()).hexdigest()  # pepper is required
    pepper = demo.ctx.settings.key_pepper.encode()
    assert row.secret_hash == hmac.new(pepper, secret.encode(), hashlib.sha256).hexdigest()


def test_a_database_copy_with_a_different_pepper_cannot_verify_keys(demo):
    issued = demo.ctx.keys.create("acme", ["read:work_orders"])
    other = KeyStore(demo.ctx.sessions, b"some-other-pepper-" * 3, demo.clock, demo.ctx.ids)
    assert demo.ctx.keys.verify(issued.token) is not None
    assert other.verify(issued.token) is None


@pytest.mark.parametrize(
    "token",
    ["", "pak", "pak_short_secret", "xyz_0123456789abcdef_" + "a" * 43, "pak_0123456789abcdeF_x"],
)
def test_malformed_tokens_are_rejected_without_a_lookup(token):
    assert parse_token(token) is None


def test_verify_accepts_the_right_secret_only(demo):
    token = demo.partner_key.token
    assert demo.ctx.keys.verify(token).consumer == "acme-scheduling"
    assert demo.ctx.keys.verify(token[:-1] + ("a" if token[-1] != "a" else "b")) is None
    unknown_id = "pak_" + "0" * 16 + token[len(demo.partner_key.key_id) :]
    assert demo.ctx.keys.verify(unknown_id) is None


def test_comparison_is_constant_time_even_for_unknown_key_ids(demo, monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(keys_module.hmac, "compare_digest", spy)
    token = demo.partner_key.token
    demo.ctx.keys.verify("pak_" + "0" * 16 + token[len(demo.partner_key.key_id) :])
    demo.ctx.keys.verify(token)
    assert calls == [(64, 64), (64, 64)]


def test_scopes_are_enforced_per_endpoint(demo, client):
    reporting = {"Authorization": f"Bearer {demo.readonly_key.token}"}
    assert client.get("/v1/work_orders", headers=reporting).status_code == 200
    r = client.get(f"/v1/sites/{demo.site_ids[0]}", headers=reporting)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "insufficient_scope"
    r = client.post(
        f"/v1/work_orders/{demo.work_order_ids[0]}/status_updates",
        headers={**reporting, "Idempotency-Key": "k"},
        json={"status": "in_progress", "occurred_at": "2026-03-03T14:00:00Z"},
    )
    assert r.status_code == 403


def test_unknown_scopes_cannot_be_issued(demo):
    with pytest.raises(ValueError, match="unknown scopes"):
        demo.ctx.keys.create("acme", ["read:everything"])


def test_missing_and_bad_keys_get_401(client, demo):
    r = client.get("/v1/work_orders")
    assert (r.status_code, r.json()["error"]["code"]) == (401, "missing_api_key")
    r = client.get("/v1/work_orders", headers={"Authorization": "Basic abc"})
    assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_api_key")
    r = client.get("/v1/work_orders", headers={"Authorization": "Bearer pak_nope"})
    assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_api_key")


def test_rotation_keeps_both_keys_valid_for_the_overlap_then_only_the_new(demo, client):
    old = demo.partner_key
    new = demo.ctx.keys.rotate(old.key_id, overlap=timedelta(hours=24))
    assert new.key_id != old.key_id and new.scopes == old.scopes
    for token in (old.token, new.token):
        r = client.get("/v1/work_orders", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
    demo.clock.advance(hours=23, minutes=59)
    assert demo.ctx.keys.verify(old.token) is not None
    demo.clock.advance(minutes=1)
    assert demo.ctx.keys.verify(old.token) is None
    assert demo.ctx.keys.verify(new.token) is not None
    assert _row(demo, old.key_id).replaced_by == new.key_id


def test_rotating_twice_never_extends_the_old_keys_life(demo):
    old = demo.partner_key
    demo.ctx.keys.rotate(old.key_id, overlap=timedelta(hours=1))
    demo.ctx.keys.rotate(old.key_id, overlap=timedelta(hours=48))
    demo.clock.advance(hours=1)
    assert demo.ctx.keys.verify(old.token) is None


def test_revoke_takes_effect_on_the_next_request(demo, client, auth):
    assert client.get("/v1/work_orders", headers=auth).status_code == 200
    demo.ctx.keys.revoke(demo.partner_key.key_id)
    r = client.get("/v1/work_orders", headers=auth)
    assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_api_key")


def test_revoking_one_partner_leaves_the_others_working(demo, client):
    demo.ctx.keys.revoke(demo.partner_key.key_id)
    reporting = {"Authorization": f"Bearer {demo.readonly_key.token}"}
    assert client.get("/v1/work_orders", headers=reporting).status_code == 200


def test_rate_limit_per_key_with_retry_after_and_refill(demo, client):
    issued = demo.ctx.keys.create("tiny", ["read:work_orders"], rate_limit_per_minute=3)
    headers = {"Authorization": f"Bearer {issued.token}"}
    remaining = [client.get("/v1/work_orders", headers=headers) for _ in range(3)]
    assert [r.headers["RateLimit-Remaining"] for r in remaining] == ["2", "1", "0"]
    r = client.get("/v1/work_orders", headers=headers)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    assert r.headers["Retry-After"] == "20"
    # Another key is unaffected.
    other = {"Authorization": f"Bearer {demo.partner_key.token}"}
    assert client.get("/v1/work_orders", headers=other).status_code == 200
    demo.clock.advance(seconds=20)
    assert client.get("/v1/work_orders", headers=headers).status_code == 200
    assert client.get("/v1/work_orders", headers=headers).status_code == 429


def test_last_used_is_recorded_at_most_once_a_minute(demo, client, auth):
    assert _row(demo, demo.partner_key.key_id).last_used_at is None
    client.get("/v1/work_orders", headers=auth)
    first = _row(demo, demo.partner_key.key_id).last_used_at
    assert first == demo.clock.now()
    demo.clock.advance(seconds=30)
    client.get("/v1/work_orders", headers=auth)
    assert _row(demo, demo.partner_key.key_id).last_used_at == first
    demo.clock.advance(seconds=31)
    client.get("/v1/work_orders", headers=auth)
    assert _row(demo, demo.partner_key.key_id).last_used_at == demo.clock.now()


def test_hash_secret_is_hmac_sha256():
    assert hash_secret(b"p", "s") == hmac.new(b"p", b"s", hashlib.sha256).hexdigest()
