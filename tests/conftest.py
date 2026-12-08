import pytest
from fastapi.testclient import TestClient

from partner_api_kit.demo import build_demo


@pytest.fixture
def demo():
    return build_demo()


@pytest.fixture
def client(demo):
    return TestClient(demo.app, raise_server_exceptions=False)


@pytest.fixture
def auth(demo):
    return {"Authorization": f"Bearer {demo.partner_key.token}"}
