"""Shared fixtures: an isolated home (no real ~/.corra, no real CORRA_* variables), a fake clock
and sleep, and clients wired to a respx mock of the token endpoint and the product."""
from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, List

import httpx
import pytest
import respx

import corra
from corra import auth

KEY_ID = "CAKQ2D7N4V6X2Z3B5C7H"
SECRET = "s3cr3t-EXAMPLE-not-real-0123456789abcdefgh"[:40]
ORG = "7f9c2b1e-0000-4000-8000-000000000001"
REGION = "dev"
TOKEN_URL = f"https://{REGION}-id.corra.timefiber.co/oauth2/token"
ENDPOINTS = {
    "datawarehouse": f"https://{REGION}-console.corra.timefiber.co/api/public",
    "intelligence": f"https://{REGION}.corra.timefiber.co/v1/analytics",
    "dbaas": f"https://{REGION}-dbaas-api.corra.timefiber.co",
}


def make_jwt(claims: Dict[str, Any]) -> str:
    def b64(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{b64({'alg': 'RS256', 'typ': 'at+jwt'})}.{b64(claims)}.c2lnbmF0dXJl"


class Sleeper:
    """Records sleeps instead of sleeping; advances a fake monotonic clock."""

    def __init__(self) -> None:
        self.calls: List[float] = []
        self.now = 1000.0

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No real credentials or config can leak into a test."""
    import os

    for name in list(os.environ):
        if name.startswith("CORRA_") or name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                                                 "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CORRA_CONFIG_FILE", str(home / ".corra" / "config"))
    monkeypatch.setenv("CORRA_SHARED_CREDENTIALS_FILE", str(home / ".corra" / "credentials"))
    auth.clear_token_cache()
    corra.DEFAULT_SESSION = None
    yield home
    auth.clear_token_cache()
    corra.DEFAULT_SESSION = None


@pytest.fixture
def sleeper(monkeypatch) -> Sleeper:
    s = Sleeper()
    monkeypatch.setattr(time, "sleep", s)
    monkeypatch.setattr(time, "monotonic", s.clock)
    return s


@pytest.fixture
def token_claims() -> Dict[str, Any]:
    return {"iss": f"https://{REGION}-id.corra.timefiber.co", "sub": KEY_ID, "client_id": KEY_ID, "org": ORG,
            "aud": "urn:corra:api:datawarehouse", "roles": ["file_uploader"]}


@pytest.fixture
def mock(token_claims):
    """A respx router with a working token endpoint; product routes are added per test."""
    counter = {"n": 0}

    def token(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        claims = dict(token_claims, jti=f"t{counter['n']}")
        return httpx.Response(200, json={"access_token": make_jwt(claims), "token_type": "Bearer",
                                         "expires_in": 900, "scope": ""})

    with respx.mock(assert_all_called=False) as router:
        router.post(TOKEN_URL).mock(side_effect=token)
        router.token_requests = counter  # type: ignore[attr-defined]
        yield router


@pytest.fixture
def make_client(sleeper, mock):
    clients = []

    def factory(service: str, **kwargs: Any):
        kwargs.setdefault("region_name", REGION)
        kwargs.setdefault("access_key_id", KEY_ID)
        kwargs.setdefault("secret_access_key", SECRET)
        client = corra.client(service, **kwargs)
        clients.append(client)
        return client

    yield factory
    for c in clients:
        c.close()


@pytest.fixture
def planned_config():
    return corra.Config(enable_planned_operations=True)
