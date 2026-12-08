from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from partner_api_kit import create_app, db
from partner_api_kit.config import DEV_PEPPER, Settings
from partner_api_kit.demo import build_demo

GOOD_PEPPER = "p" * 40
ROUTES = [
    ("GET", "/v1/work_orders"),
    ("GET", "/v1/work_orders/wo_x"),
    ("GET", "/v1/sites/site_x"),
    ("POST", "/v1/work_orders/wo_x/status_updates"),
]


def _client(settings):
    engine = db.make_engine("sqlite://")
    db.create_schema(engine, datetime.now(UTC))
    return TestClient(create_app(settings, engine=engine), raise_server_exceptions=False)


def test_production_is_the_default_mode():
    assert Settings.from_env({}).is_production
    assert Settings.from_env({"PAK_ENV": "development"}).is_production is False


@pytest.mark.parametrize(
    "settings, problem",
    [
        (Settings(database_url="sqlite://"), "PAK_KEY_PEPPER is not set"),
        (Settings(database_url="sqlite://", key_pepper="short"), "shorter than 32"),
        (Settings(database_url="sqlite://", key_pepper=DEV_PEPPER), "development pepper"),
        (Settings(key_pepper=GOOD_PEPPER), "PAK_DATABASE_URL is not set"),
        (Settings(env="prod", database_url="sqlite://", key_pepper=GOOD_PEPPER), "PAK_ENV"),
    ],
)
def test_missing_config_in_production_means_503_on_every_partner_route(settings, problem):
    client = _client(settings)
    any_key = {"Authorization": "Bearer pak_0123456789abcdef_" + "a" * 43}
    for method, path in ROUTES:
        r = client.request(method, path, headers={**any_key, "Idempotency-Key": "k"}, json={})
        assert r.status_code == 503, (method, path)
        assert r.json()["error"]["code"] == "service_misconfigured"
    health = client.get("/healthz")
    assert health.status_code == 503
    assert any(problem in p for p in health.json()["problems"])


def test_misconfiguration_wins_over_a_missing_key():
    client = _client(Settings(database_url="sqlite://"))
    assert client.get("/v1/work_orders").status_code == 503


def test_problems_never_include_secret_values():
    settings = Settings(database_url="sqlite://", key_pepper="tooshort-secret")
    assert not any("tooshort-secret" in p for p in settings.problems())


def test_development_mode_runs_with_the_dev_pepper():
    client = _client(Settings(env="development", database_url="sqlite://"))
    ctx = client.app.state.ctx
    issued = ctx.keys.create("dev", ["read:work_orders"])
    r = client.get("/v1/work_orders", headers={"Authorization": f"Bearer {issued.token}"})
    assert r.status_code == 200
    assert client.get("/healthz").json() == {"status": "ok"}


def test_unreadable_key_store_means_503_not_401_and_not_200():
    demo = build_demo()
    client = TestClient(demo.app, raise_server_exceptions=False)
    headers = {"Authorization": f"Bearer {demo.partner_key.token}"}
    assert client.get("/v1/work_orders", headers=headers).status_code == 200
    with demo.ctx.engine.begin() as conn:
        conn.execute(text("DROP TABLE api_keys"))
    r = client.get("/v1/work_orders", headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "key_store_unavailable"
    assert client.get("/healthz").status_code == 503


def test_a_changed_pepper_locks_everyone_out_rather_than_letting_anyone_in():
    demo = build_demo()
    token = demo.partner_key.token
    settings = Settings(database_url="sqlite://", key_pepper="q" * 40)
    app = create_app(settings, engine=demo.ctx.engine, clock=demo.clock)
    r = TestClient(app).get("/v1/work_orders", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
