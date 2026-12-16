"""The MCP add-on's sign-in: client assertions, discovery, the token cache and its renewal, settings, and the
mapping of token-endpoint and tool errors to the SDK's exception families."""
from __future__ import annotations

import functools
import json
import time
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

import anyio
import httpx2
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from corra import exceptions as core
from corra.mcp import (
    McpDiscoveryError,
    SigningKey,
    WarehouseAuth,
    capabilities_server_url,
    client_assertion,
    discover_capabilities,
    discover_warehouse,
    resolve_warehouse_settings,
)
from corra.mcp import exceptions as mcp_errors
from corra.mcp.discovery import authorization_server_metadata_url, canonical_url, protected_resource_metadata_url
from corra.mcp.warehouse import WarehouseMcpClient
from tests.mcp_fake import CLIENT_ID, verify_assertion

ORIGIN = "https://warehouse-mcp.example.com"
MCP_URL = f"{ORIGIN}/mcp"
TOKEN_URL = f"{ORIGIN}/oauth/token"

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def pem(key: Any) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


KEYS = {
    "EdDSA": ed25519.Ed25519PrivateKey.generate(),
    "ES256": ec.generate_private_key(ec.SECP256R1()),
    "RS256": rsa.generate_private_key(public_exponent=65537, key_size=2048),
}


# ── client assertions ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("alg,key_name", [("EdDSA", "EdDSA"), ("Ed25519", "EdDSA"), ("ES256", "ES256"),
                                          ("RS256", "RS256"), ("PS256", "RS256"), (None, "ES256")])
def test_assertion_is_signed_and_shaped_as_the_server_requires(alg, key_name):
    key = KEYS[key_name]
    signing = SigningKey.from_pem(pem(key), alg)
    token = client_assertion(signing, CLIENT_ID, ORIGIN, clock=lambda: 1_800_000_000)
    verified = verify_assertion(token, key.public_key())
    header, claims = verified["header"], verified["claims"]
    assert header == {"alg": signing.algorithm, "typ": "JWT"}  # never kid, jku, jwk or x5u
    assert claims["iss"] == claims["sub"] == CLIENT_ID and claims["aud"] == ORIGIN
    assert claims["iat"] == 1_800_000_000 and claims["exp"] - claims["iat"] == 120
    assert len(claims["jti"]) == 32 and int(claims["jti"], 16) >= 0
    assert client_assertion(signing, CLIENT_ID, ORIGIN).split(".")[1] != token.split(".")[1]  # a fresh jti


def test_assertion_default_algorithms_and_raw_es256_signature():
    assert SigningKey.from_pem(pem(KEYS["EdDSA"])).algorithm == "EdDSA"
    assert SigningKey.from_pem(pem(KEYS["RS256"])).algorithm == "RS256"
    es = SigningKey.from_pem(pem(KEYS["ES256"]))
    token = client_assertion(es, CLIENT_ID, ORIGIN)
    import base64

    sig = token.split(".")[2]
    assert es.algorithm == "ES256" and len(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))) == 64
    assert "PRIVATE" not in repr(es)


@pytest.mark.parametrize("key,alg,message", [
    (ec.generate_private_key(ec.SECP384R1()), None, "P-256"),
    (rsa.generate_private_key(public_exponent=65537, key_size=1024), None, "2048"),
    (ed25519.Ed25519PrivateKey.generate(), "ES256", "does not fit"),
    (ec.generate_private_key(ec.SECP256R1()), "RS256", "does not fit"),
])
def test_unusable_keys_are_refused(key, alg, message):
    with pytest.raises(core.InvalidConfigError, match=message):
        SigningKey.from_pem(pem(key), alg)


def test_unreadable_key_file(tmp_path):
    with pytest.raises(core.InvalidConfigError, match="Cannot read"):
        SigningKey.from_file(str(tmp_path / "missing.pem"))
    bad = tmp_path / "bad.pem"
    bad.write_text("-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----\n")
    with pytest.raises(core.InvalidConfigError, match="not a readable PEM"):
        SigningKey.from_file(str(bad))


# ── a fake authorization server on httpx2.MockTransport ────────────────────────────────────

class FakeAS:
    def __init__(self, *, lifetime: int = 600, prm: Optional[Dict[str, Any]] = None,
                 metadata: Optional[Dict[str, Any]] = None) -> None:
        self.lifetime = lifetime
        self.prm = prm or {"resource": MCP_URL, "authorization_servers": [ORIGIN],
                           "scopes_supported": ["warehouse:metrics"], "bearer_methods_supported": ["header"]}
        self.metadata = metadata or {
            "issuer": ORIGIN, "token_endpoint": TOKEN_URL, "grant_types_supported": ["client_credentials"],
            "token_endpoint_auth_methods_supported": ["private_key_jwt"],
            "token_endpoint_auth_signing_alg_values_supported": ["EdDSA", "ES256"],
            "scopes_supported": ["warehouse:metrics", "warehouse:sql"]}
        self.forms: List[Dict[str, List[str]]] = []
        self.paths: List[str] = []
        self.issued: List[str] = []
        self.valid: set = set()
        self.refuse: Optional[tuple] = None
        self.mcp_calls: List[str] = []
        self.always_401 = False

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(200, json=self.prm)
        if request.url.path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, json=self.metadata)
        if request.url.path == "/oauth/token":
            self.forms.append(parse_qs(request.content.decode()))
            if self.refuse:
                status, error, headers = self.refuse
                return httpx2.Response(status, json={"error": error, "error_description": f"{error} described"},
                                       headers=headers)
            token = f"at-{len(self.issued) + 1}"
            self.issued.append(token)
            self.valid.add(token)
            return httpx2.Response(200, json={"access_token": token, "token_type": "Bearer",
                                              "expires_in": self.lifetime, "scope": "warehouse:metrics"})
        if request.url.path == "/mcp":
            bearer = request.headers.get("authorization", "")
            self.mcp_calls.append(bearer)
            if self.always_401 or bearer.removeprefix("Bearer ") not in self.valid:
                return httpx2.Response(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
            return httpx2.Response(200, json={"ok": True, "body": json.loads(request.content or b"{}")})
        return httpx2.Response(404)


def make_auth(fake: FakeAS, *, clock=None, **kwargs) -> WarehouseAuth:
    key = SigningKey.from_pem(pem(KEYS["EdDSA"]))
    return WarehouseAuth(MCP_URL, CLIENT_ID, key, clock=clock or time.monotonic, **kwargs)


# ── discovery ──────────────────────────────────────────────────────────────────────────────

def test_metadata_urls_use_path_insertion():
    assert protected_resource_metadata_url("HTTPS://Warehouse-MCP.example.com/mcp/") == \
        "https://warehouse-mcp.example.com/.well-known/oauth-protected-resource/mcp"
    assert authorization_server_metadata_url("https://id.example.com/tenant") == \
        "https://id.example.com/.well-known/oauth-authorization-server/tenant"
    assert canonical_url("https://A.example.com/mcp/?x=1") == "https://a.example.com/mcp"
    with pytest.raises(McpDiscoveryError):
        canonical_url("warehouse-mcp.example.com/mcp")


def test_discovery_reads_both_documents():
    fake = FakeAS()
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler)) as http:
        endpoint = discover_warehouse(MCP_URL, http_client=http)
    assert endpoint.resource == MCP_URL and endpoint.issuer == ORIGIN and endpoint.token_endpoint == TOKEN_URL
    assert endpoint.resource_scopes_supported == ("warehouse:metrics",) and not endpoint.mtls
    assert fake.paths == ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server"]


@pytest.mark.parametrize("prm,metadata,mtls,reason", [
    ({"resource": f"{ORIGIN}/other", "authorization_servers": [ORIGIN]}, None, False, "not 'https://"),
    ({"resource": MCP_URL, "authorization_servers": []}, None, False, "no authorization_servers"),
    (None, {"issuer": "https://elsewhere.example.com", "token_endpoint": TOKEN_URL}, False, "issuer"),
    (None, {"issuer": ORIGIN}, False, "no token_endpoint"),
    (None, {"issuer": ORIGIN, "token_endpoint": TOKEN_URL, "grant_types_supported": ["authorization_code"]},
     False, "client_credentials"),
    (None, {"issuer": ORIGIN, "token_endpoint": TOKEN_URL, "token_endpoint_auth_methods_supported": ["none"]},
     False, "private_key_jwt"),
    (None, None, True, "self_signed_tls_client_auth"),
])
def test_discovery_refuses_metadata_that_does_not_fit(prm, metadata, mtls, reason):
    fake = FakeAS(prm=prm, metadata=metadata)
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler)) as http, \
            pytest.raises(McpDiscoveryError, match=reason) as caught:
        discover_warehouse(MCP_URL, mtls=mtls, http_client=http)
    assert isinstance(caught.value, core.CorraError) and not isinstance(caught.value, core.ClientError)


@pytest.mark.parametrize("answer,reason", [(httpx2.Response(404), "HTTP 404"),
                                           (httpx2.Response(200, content=b"<html>"), "not JSON"),
                                           (httpx2.Response(200, json=[1]), "not a JSON object")])
def test_discovery_refuses_unreadable_answers(answer, reason):
    with httpx2.Client(transport=httpx2.MockTransport(lambda request: answer)) as http, \
            pytest.raises(McpDiscoveryError, match=reason):
        discover_warehouse(MCP_URL, http_client=http)


def test_capabilities_helpers(monkeypatch):
    monkeypatch.setenv("CORRA_MCP_CAPABILITIES_URL", "https://Capabilities.example.com/mcp/w/ws_1")
    assert capabilities_server_url() == "https://capabilities.example.com/mcp"
    assert capabilities_server_url(workspace_id="ws_42") == "https://capabilities.example.com/mcp/w/ws_42"
    with pytest.raises(ValueError):
        capabilities_server_url(workspace_id="../admin")
    origin = "https://capabilities.example.com"
    url = f"{origin}/mcp/w/ws_42"
    documents = {
        "/.well-known/oauth-protected-resource/mcp/w/ws_42": {"resource": url, "authorization_servers": [origin],
                                                               "scopes_supported": ["corra.capabilities"]},
        "/.well-known/oauth-authorization-server": {
            "issuer": origin, "authorization_endpoint": f"{origin}/oauth/authorize",
            "token_endpoint": f"{origin}/oauth/token", "registration_endpoint": f"{origin}/oauth/register",
            "revocation_endpoint": f"{origin}/oauth/revoke", "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["corra.capabilities"]},
    }
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=documents[request.url.path]))
    with httpx2.Client(transport=transport) as http:
        endpoint = discover_capabilities(url, http_client=http)
    server = endpoint.authorization_server
    assert server.authorization_endpoint == f"{origin}/oauth/authorize"
    assert server.registration_endpoint and server.revocation_endpoint and server.code_challenge_methods_supported == ("S256",)
    del documents["/.well-known/oauth-authorization-server"]["authorization_endpoint"]
    with httpx2.Client(transport=transport) as http, pytest.raises(McpDiscoveryError, match="authorization_endpoint"):
        discover_capabilities(url, http_client=http)


def test_no_capabilities_url_names_the_setting():
    with pytest.raises(core.InvalidConfigError, match="CORRA_MCP_CAPABILITIES_URL"):
        capabilities_server_url()


# ── the token: request, cache, renewal ─────────────────────────────────────────────────────

def test_token_request_and_bearer(monkeypatch):
    fake = FakeAS()
    auth = make_auth(fake, scope="warehouse:metrics")
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler), auth=auth) as http:
        assert http.post(MCP_URL, json={"a": 1}).json()["body"] == {"a": 1}
        assert http.post(MCP_URL, json={"b": 2}).status_code == 200
    assert len(fake.forms) == 1  # cached: one token for both requests
    form = {k: v[0] for k, v in fake.forms[0].items()}
    assert form["grant_type"] == "client_credentials" and form["resource"] == MCP_URL
    assert form["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
    assert form["scope"] == "warehouse:metrics" and "client_id" not in form
    assert verify_assertion(form["client_assertion"], KEYS["EdDSA"].public_key())["claims"]["aud"] == ORIGIN
    assert fake.mcp_calls == ["Bearer at-1", "Bearer at-1"]
    assert "at-1" not in repr(auth.token) and auth.endpoint and auth.endpoint.token_endpoint == TOKEN_URL


def test_scope_is_left_out_by_default_and_mtls_sends_the_client_id():
    fake = FakeAS(metadata={"issuer": ORIGIN, "token_endpoint": TOKEN_URL,
                            "token_endpoint_auth_methods_supported": ["private_key_jwt", "self_signed_tls_client_auth"],
                            "tls_client_certificate_bound_access_tokens": True})
    auth = WarehouseAuth(MCP_URL, CLIENT_ID, None, mtls=True)
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler)) as http:
        auth.get_token(http)
    form = {k: v[0] for k, v in fake.forms[0].items()}
    assert form == {"grant_type": "client_credentials", "client_id": CLIENT_ID, "resource": MCP_URL}
    assert auth.endpoint is not None and auth.endpoint.mtls
    with pytest.raises(ValueError):
        WarehouseAuth(MCP_URL, CLIENT_ID, None)


def test_token_is_renewed_before_it_expires():
    now = [1000.0]
    fake = FakeAS(lifetime=600)
    auth = make_auth(fake, clock=lambda: now[0])
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler), auth=auth) as http:
        http.post(MCP_URL, json={})
        now[0] += 539  # 61 s left: still used
        http.post(MCP_URL, json={})
        assert len(fake.forms) == 1
        now[0] += 2  # 59 s left: renewed first
        http.post(MCP_URL, json={})
    assert len(fake.forms) == 2 and fake.mcp_calls[-1] == "Bearer at-2"


def test_short_lived_tokens_renew_at_half_their_lifetime():
    now = [0.0]
    fake = FakeAS(lifetime=60)
    auth = make_auth(fake, clock=lambda: now[0])
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler)) as http:
        first = auth.get_token(http)
        now[0] = 29
        assert auth.get_token(http) is first
        now[0] = 31
        assert auth.get_token(http) is not first


def test_a_refused_token_is_replaced_and_the_request_sent_once_more():
    fake = FakeAS()
    auth = make_auth(fake)
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler), auth=auth) as http:
        http.post(MCP_URL, json={})
        fake.valid.clear()  # revoked, or past the workload's expiry date
        response = http.post(MCP_URL, json={"again": True})
        assert response.status_code == 200 and response.json()["body"] == {"again": True}
        assert fake.mcp_calls == ["Bearer at-1", "Bearer at-1", "Bearer at-2"]
        fake.always_401 = True
        assert http.post(MCP_URL, json={}).status_code == 401  # renewed and retried once only
    assert len(fake.forms) == 3


@pytest.mark.anyio
async def test_async_renewal_is_single_flight():
    fake = FakeAS()

    async def slow(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/oauth/token":
            await anyio.sleep(0.05)
        return fake.handler(request)

    auth = make_auth(fake)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(slow), auth=auth) as http:
        async with anyio.create_task_group() as group:
            for n in range(8):
                group.start_soon(functools.partial(http.post, MCP_URL, json={"n": n}))
        assert len(fake.forms) == 1 and set(fake.mcp_calls) == {"Bearer at-1"}
        fake.valid.clear()
        async with anyio.create_task_group() as group:
            for n in range(4):
                group.start_soon(functools.partial(http.post, MCP_URL, json={"n": n}))
    assert len(fake.forms) == 2  # every 401 shared the one renewal
    assert (await auth.aget_token()).value == "at-2"


# ── token endpoint errors ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,error,cls,category", [
    (401, "invalid_client", core.InvalidClientError, core.AuthenticationError),
    (400, "invalid_target", core.InvalidTargetError, core.ValidationError),
    (400, "invalid_request", mcp_errors.InvalidRequestError, core.ValidationError),
    (400, "invalid_scope", mcp_errors.InvalidScopeError, core.ValidationError),
    (400, "unsupported_grant_type", mcp_errors.UnsupportedGrantTypeError, core.ValidationError),
    (400, "unauthorized_client", mcp_errors.UnauthorizedClientError, core.AccessDeniedError),
    (503, "temporarily_unavailable", mcp_errors.TemporarilyUnavailableError, core.ServiceUnavailableError),
    (500, "server_error", core.TokenRequestError, core.ServiceUnavailableError),
])
def test_token_errors_map_to_the_sdk_families(status, error, cls, category):
    fake = FakeAS()
    fake.refuse = (status, error, {"X-Request-ID": "req-42", "Retry-After": "300"})
    auth = make_auth(fake)
    with httpx2.Client(transport=httpx2.MockTransport(fake.handler), auth=auth) as http, \
            pytest.raises(cls) as caught:
        http.post(MCP_URL, json={})
    err = caught.value
    assert isinstance(err, category) and isinstance(err, core.TokenRequestError)
    assert err.code == error and err.message == f"{error} described" and err.http_status == status
    assert err.request_id == "req-42" and err.retry_after == 300.0 and err.service_name == "warehouse-mcp"
    assert fake.forms[0]["client_assertion"][0] not in str(err)
    assert fake.mcp_calls == []  # nothing reached the MCP endpoint


# ── tool results ───────────────────────────────────────────────────────────────────────────

class Block:
    def __init__(self, text: str) -> None:
        self.text = text


class Result:
    def __init__(self, document: Optional[Dict[str, Any]], *, error: bool, text: str = "") -> None:
        self.structured_content = document
        self.is_error = error
        self.content = [Block(text or json.dumps(document))]


class FakeSession:
    def __init__(self, *answers: Result) -> None:
        self.answers = list(answers)
        self.calls: List[tuple] = []

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Result:
        self.calls.append((name, arguments))
        return self.answers.pop(0)


def denied(reason: str, **extra: Any) -> Result:
    return Result({"schema": "corra.warehouse-mcp.result/1", "tool": "query_metric", "denied": True, "reason": reason,
                   "reason_label": f"{reason} label", "policy": "p", "deny_event_id": "dny_1", "call_id": "call_1",
                   "untrusted_text": "…", **extra}, error=True)


def failed(code: str) -> Result:
    return Result({"schema": "corra.warehouse-mcp.result/1", "tool": "query_metric", "failed": True, "code": code,
                   "message": f"{code} message", "call_id": "call_2", "untrusted_text": "…"}, error=True)


@pytest.mark.anyio
@pytest.mark.parametrize("answer,code,category", [
    (denied("budget_reached", budget_resets_at="2026-12-16T23:00:00Z"), "budget_reached", core.ThrottlingError),
    (denied("metric_out_of_scope", missing_scope={"kind": "metric", "id": "m"}), "metric_out_of_scope",
     core.AccessDeniedError),
    (denied("dimension_restricted"), "dimension_restricted", core.AccessDeniedError),
    (denied("small_cohort"), "small_cohort", core.AccessDeniedError),
    (failed("PRINCIPAL_NOT_READY"), "PRINCIPAL_NOT_READY", core.ServiceUnavailableError),
    (failed("DOWNSTREAM_UNAVAILABLE"), "DOWNSTREAM_UNAVAILABLE", core.ServiceUnavailableError),
    (failed("CUT_OFF"), "CUT_OFF", core.ServiceUnavailableError),
    (failed("NOT_FOUND"), "NOT_FOUND", core.ResourceNotFoundError),
    (failed("VALIDATION_FAILED"), "VALIDATION_FAILED", core.ValidationError),
    (failed("SQL_REJECTED"), "SQL_REJECTED", core.ValidationError),
    (failed("TOOL_NOT_GRANTED"), "TOOL_NOT_GRANTED", core.AccessDeniedError),
    (failed("WORKLOAD_REVOKED"), "WORKLOAD_REVOKED", core.AuthenticationError),
    (Result(None, error=True, text="Error executing tool query_metric: 1 validation error"), "INVALID_ARGUMENTS",
     core.ValidationError),
])
async def test_tool_refusals_and_failures_map_to_the_sdk_families(answer, code, category):
    client = WarehouseMcpClient(FakeSession(answer), auth=None)  # type: ignore[arg-type]
    with pytest.raises(category) as caught:
        await client.query_metric(metric_id="m", time_range={"start": "2026-01-01", "end": "2026-01-31"})
    err = caught.value
    assert err.code == code and err.operation_name == "query_metric" and err.service_name == "warehouse-mcp"
    assert type(err).__name__ == core.class_name_for_code(code)
    if code == "budget_reached":
        assert err.details["budget_resets_at"] == "2026-12-16T23:00:00Z" and err.details["deny_event_id"] == "dny_1"
    if code == "metric_out_of_scope":
        assert err.details["missing_scope"] == {"kind": "metric", "id": "m"} and err.request_id == "call_1"
    if code == "INVALID_ARGUMENTS":
        assert "validation error" in err.message


@pytest.mark.anyio
async def test_job_polling_and_none_arguments_left_out(monkeypatch):
    running = {"tool": "query_metric", "job": {"job_id": "job_1", "status": "running", "poll_after_ms": 1}}
    done = {"tool": "query_metric", "rows": [[1]], "job": {"job_id": "job_1", "status": "succeeded"}}
    session = FakeSession(Result(running, error=False), Result(running, error=False), Result(done, error=False))
    client = WarehouseMcpClient(session, auth=None)  # type: ignore[arg-type]
    import datetime

    result = await client.query_metric(metric_id="m", grain="month",
                                       time_range={"start": datetime.date(2026, 1, 1), "end": "2026-01-31"})
    assert result["rows"] == [[1]]
    assert session.calls[0] == ("query_metric", {"metric_id": "m", "grain": "month",
                                                 "time_range": {"start": "2026-01-01", "end": "2026-01-31"}})
    assert session.calls[1:] == [("get_query_job", {"job_id": "job_1"})] * 2
    session = FakeSession(Result(running, error=False))
    assert (await WarehouseMcpClient(session, None).query_metric(  # type: ignore[arg-type]
        metric_id="m", time_range={"start": "2026-01-01", "end": "2026-01-31"}, wait=False))["job"]["status"] == "running"
    failed_job = {"tool": "query_metric", "job": {"job_id": "job_1", "status": "failed",
                                                  "error": {"code": "STATEMENT_TIMEOUT", "message": "too slow"}}}
    with pytest.raises(core.ClientError) as caught:
        await WarehouseMcpClient(FakeSession(Result(failed_job, error=False)), None).query_metric(  # type: ignore
            metric_id="m", time_range={"start": "2026-01-01", "end": "2026-01-31"})
    assert caught.value.code == "STATEMENT_TIMEOUT" and caught.value.message == "too slow"
    cancelled = {"tool": "query_metric", "job": {"job_id": "job_1", "status": "cancelled"}}
    with pytest.raises(core.ConflictError, match="QUERY_JOB_CANCELLED"):
        await WarehouseMcpClient(FakeSession(Result(cancelled, error=False)), None).query_metric(  # type: ignore
            metric_id="m", time_range={"start": "2026-01-01", "end": "2026-01-31"})
    with pytest.raises(core.WaiterError):
        await WarehouseMcpClient(FakeSession(*[Result(running, error=False)] * 5), None).query_metric(  # type: ignore
            metric_id="m", time_range={"start": "2026-01-01", "end": "2026-01-31"}, max_wait_seconds=0)


# ── settings ───────────────────────────────────────────────────────────────────────────────

def test_settings_precedence_code_environment_profile(isolated, monkeypatch):
    config = isolated / ".corra" / "config"
    config.parent.mkdir(exist_ok=True)
    config.write_text("[default]\nmcp_warehouse_url = https://profile.example.com/mcp\n"
                      "mcp_warehouse_client_id = wid_profile\nmcp_warehouse_private_key_file = /keys/profile.pem\n"
                      "read_timeout = 90\n\n[profile workload]\nmcp_warehouse_url = https://other.example.com/mcp\n"
                      "mcp_warehouse_client_id = wid_other\nmcp_warehouse_client_cert_file = /keys/cert.pem\n")
    settings = resolve_warehouse_settings()
    assert (settings.url, settings.client_id, settings.private_key_file) == (
        "https://profile.example.com/mcp", "wid_profile", "/keys/profile.pem")
    assert settings.read_timeout == 90.0 and settings.connect_timeout == 10.0 and not settings.mtls
    monkeypatch.setenv("CORRA_MCP_WAREHOUSE_CLIENT_ID", "wid_env")
    monkeypatch.setenv("CORRA_MCP_WAREHOUSE_SCOPE", "warehouse:metrics warehouse:sql")
    settings = resolve_warehouse_settings(url="https://code.example.com/mcp")
    assert (settings.url, settings.client_id, settings.scope) == (
        "https://code.example.com/mcp", "wid_env", "warehouse:metrics warehouse:sql")
    other = resolve_warehouse_settings(profile="workload")
    assert other.url == "https://other.example.com/mcp" and other.mtls
    with pytest.raises(core.ProfileNotFoundError):
        resolve_warehouse_settings(profile="nope")
    import corra

    monkeypatch.delenv("CORRA_MCP_WAREHOUSE_CLIENT_ID")
    assert resolve_warehouse_settings(session=corra.Session(profile_name="workload")).client_id == "wid_other"


@pytest.mark.parametrize("env,missing", [
    ({}, "CORRA_MCP_WAREHOUSE_URL"),
    ({"CORRA_MCP_WAREHOUSE_URL": MCP_URL}, "CORRA_MCP_WAREHOUSE_CLIENT_ID"),
    ({"CORRA_MCP_WAREHOUSE_URL": MCP_URL, "CORRA_MCP_WAREHOUSE_CLIENT_ID": CLIENT_ID},
     "CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE"),
    ({"CORRA_MCP_WAREHOUSE_URL": MCP_URL, "CORRA_MCP_WAREHOUSE_CLIENT_ID": CLIENT_ID,
      "CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE": "k.pem", "CORRA_READ_TIMEOUT": "soon"}, "read_timeout"),
])
def test_missing_settings_name_what_to_set(env, missing):
    with pytest.raises(core.InvalidConfigError, match=missing):
        resolve_warehouse_settings(env=env)
    with pytest.raises(TypeError):
        resolve_warehouse_settings(env=env, password="x")
