"""The behaviour the three Corra SDKs share (sdkregen BRIEF): response metadata, deprecation
warnings, RFC 9457 problems, canonical exception names, settings and defaults, and sealed
password delivery."""
from __future__ import annotations

import json
import logging
import pickle
import warnings
from pathlib import Path

import httpx
import pytest

import corra
from corra import retries
from corra.config import DEFAULTS
from corra.exceptions import (
    CATEGORIES,
    ClientError,
    CorraDeprecationWarning,
    class_name_for_code,
)
from corra.model import available_services, load_service_model
from corra.objects import ResponseMetadata, parse_rate_limits
from tests.conftest import ENDPOINTS, KEY_ID

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
DB = ENDPOINTS["dbaas"]
DW = ENDPOINTS["datawarehouse"]


# ── response metadata ───────────────────────────────────────────────────────────────────────

def test_rate_limit_parsed_from_ietf_headers():
    meta = ResponseMetadata("r", 200, {"RateLimit-Policy": '"read";q=1200;w=60, "access-key";q=100;w=60',
                                       "RateLimit": '"read";r=1100;t=30, "access-key";r=42;t=17'})
    assert meta.rate_limit == ("access-key", 100, 60, 42, 17)
    assert meta.rate_limit._asdict() == {"policy": "access-key", "limit": 100, "window_seconds": 60,
                                         "remaining": 42, "reset_seconds": 17}
    assert [r.policy for r in meta.rate_limits] == ["read", "access-key"]
    assert meta.to_dict()["RateLimit"]["remaining"] == 42


@pytest.mark.parametrize("policy,current", [
    (None, None), ("", ""), ("garbage;;;", "=;=,"), ('"access-key";q=abc;w=', '"access-key";r=;t=x'),
])
def test_rate_limit_tolerates_absent_or_malformed_headers(policy, current):
    limits = parse_rate_limits(policy, current)
    for item in limits:  # never raises; unreadable numbers are None
        assert item.limit is None or isinstance(item.limit, int)
    headers = {k: v for k, v in (("RateLimit-Policy", policy), ("RateLimit", current)) if v is not None}
    ResponseMetadata("r", 200, headers).rate_limit  # noqa: B018


@pytest.mark.parametrize("header", ["Idempotency-Replayed", "Idempotent-Replayed"])
def test_idempotency_replayed_from_either_header(header):
    assert ResponseMetadata("r", 201, {header: "true"}).idempotency_replayed is True
    assert ResponseMetadata("r", 201, {}).idempotency_replayed is False


def test_deprecation_metadata():
    meta = ResponseMetadata("r", 200, {
        "Deprecation": "@1797379200", "Sunset": "Wed, 30 Jun 2027 23:59:59 GMT",
        "Link": '<https://docs.corra.timefiber.co/x>; rel="next", '
                '<https://ng-dbaas-console.corra.timefiber.co/docs/guides/api-keys>; rel="deprecation"'})
    assert meta.deprecation == ("@1797379200", "Wed, 30 Jun 2027 23:59:59 GMT",
                                "https://ng-dbaas-console.corra.timefiber.co/docs/guides/api-keys")
    assert ResponseMetadata("r", 200, {"Link": "<https://x>; rel=next"}).deprecation is None
    assert ResponseMetadata("r", 200, {"Link": "<<<"}).deprecation is None


DEPRECATED = {"Deprecation": "@1797379200", "Sunset": "Wed, 30 Jun 2027 23:59:59 GMT",
              "Link": '<https://ng-dbaas-console.corra.timefiber.co/docs/guides/api-keys>; rel="deprecation"'}


def test_deprecation_warns_once_per_client_and_operation(make_client, mock, caplog):
    mock.get(f"{DB}/v1/regions").respond(200, json={"items": []}, headers=DEPRECATED)
    mock.get(f"{DB}/v1/sites").respond(200, json={"items": []}, headers=DEPRECATED)
    db = make_client("dbaas")
    caplog.set_level(logging.WARNING, logger="corra.deprecation")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        db.list_regions()
        db.list_regions()
        db.list_sites()
        make_client("dbaas").list_regions()  # another client warns again
    found = [w for w in caught if issubclass(w.category, CorraDeprecationWarning)]
    assert [str(w.message).split(":")[0] for w in found] == ["Corra DBaaS ListRegions", "Corra DBaaS ListSites",
                                                             "Corra DBaaS ListRegions"]
    assert str(found[0].message) == ("Corra DBaaS ListRegions: Corra marks this call deprecated "
                                     "(sunset Wed, 30 Jun 2027 23:59:59 GMT); "
                                     "see https://ng-dbaas-console.corra.timefiber.co/docs/guides/api-keys")
    assert found[0].filename == __file__  # points at the caller's line
    assert len([r for r in caplog.records if r.name == "corra.deprecation"]) == 3
    assert issubclass(CorraDeprecationWarning, FutureWarning) and corra.CorraDeprecationWarning is CorraDeprecationWarning
    assert KEY_ID not in caplog.text


def test_deprecation_on_an_error_answer_warns_too(make_client, mock):
    mock.get(f"{DB}/v1/regions").respond(403, json={"type": "x", "title": "t", "status": 403,
                                                     "code": "permission_denied"}, headers=DEPRECATED)
    with pytest.warns(CorraDeprecationWarning), pytest.raises(ClientError):
        make_client("dbaas").list_regions()


# ── RFC 9457 problems ───────────────────────────────────────────────────────────────────────

def test_problem_members_on_the_exception(make_client, mock, sleeper):
    mock.post(f"{DB}/v1/databases/d1/backups").respond(
        422, json={"type": "https://docs.corra.timefiber.co/problems/idempotency_key_reused", "title": "Key reused",
                   "status": 422, "code": "idempotency_key_reused", "detail": "That key was used for another body.",
                   "request_id": "rid-1", "errors": [{"pointer": "/label", "detail": "differs"}], "retryable": False},
        headers={"Content-Type": "application/problem+json", "Corra-Request-Id": "rid-1"})
    db = make_client("dbaas")
    with pytest.raises(db.exceptions.IdempotencyKeyReusedError) as info:
        db.create_backup(database_id="d1", idempotency_key="k-12345678")
    err = info.value
    assert isinstance(err, corra.exceptions.ValidationError)
    assert (err.code, err.detail, err.title, err.request_id, err.retryable) == (
        "idempotency_key_reused", "That key was used for another body.", "Key reused", "rid-1", False)
    assert err.errors == [{"pointer": "/label", "detail": "differs"}] and err.type.endswith("idempotency_key_reused")
    mock.get(f"{DB}/v1/databases/d2").respond(
        403, json={"type": "x", "title": "Forbidden", "status": 403, "code": "permission_denied",
                   "required_permission": "database.read", "request_id": "rid-2"},
        headers={"Content-Type": "application/problem+json"})
    with pytest.raises(corra.exceptions.AccessDeniedError) as info2:
        db.get_database(database_id="d2")
    assert info2.value.required_permission == "database.read" and info2.value.errors is None
    assert pickle.loads(pickle.dumps(info2.value)).required_permission == "database.read"


def test_retry_after_seconds_honoured_like_retry_after(make_client, mock, sleeper):
    route = mock.get(f"{DB}/v1/regions").mock(side_effect=[
        httpx.Response(429, json={"type": "x", "title": "t", "status": 429, "code": "rate_limited",
                                  "retry_after_seconds": 7}),
        httpx.Response(200, json={"items": []})])
    make_client("dbaas").list_regions()
    assert route.call_count == 2 and sleeper.calls[-1] >= 7
    mock.get(f"{DB}/v1/sites").respond(429, json={"type": "x", "title": "t", "status": 429, "code": "rate_limited",
                                                   "retry_after_seconds": 121})
    with pytest.raises(corra.exceptions.ThrottlingError) as info:  # past 120 s: raised at once
        make_client("dbaas").list_sites()
    assert info.value.retry_after_seconds == 121


# ── exception names: identical in Python, Java and .NET ──────────────────────────────────────

def test_exception_classes_equal_the_canonical_names():
    canonical = json.loads((FIXTURES / "error-names.json").read_text())["services"]
    assert set(canonical) == set(available_services())
    for service, codes in canonical.items():
        model = load_service_model(service)
        from corra.exceptions import ClientExceptions

        classes = ClientExceptions(service, model.errors)
        assert set(classes.codes) == set(codes), service
        for code, want in codes.items():
            cls = classes.codes[code]
            assert cls.__name__ == want["python"], (service, code)
            base = CATEGORIES[want["category"]] if want["category"] else ClientError
            assert cls.__bases__ == (base,), (service, code, cls.__bases__)
            assert getattr(classes, want["python"]) is cls
            assert class_name_for_code(code) == want["python"]


def test_unknown_codes_fall_back_to_the_status_category(make_client, mock):
    mock.get(f"{DW}/dw/v1/uploads/u").respond(410, json={"error": {"code": "SOMETHING_NEW", "message": "x",
                                                                   "details": {}}})
    dw = make_client("datawarehouse")
    with pytest.raises(corra.exceptions.ResourceNotFoundError) as info:
        dw.get_upload(upload_id="u")
    assert type(info.value).__name__ == "SomethingNewError"


# ── settings and defaults ───────────────────────────────────────────────────────────────────

def test_shared_defaults():
    assert DEFAULTS["max_attempts"] == 5 and DEFAULTS["connect_timeout"] == 10.0
    assert DEFAULTS["read_timeout"] == 60.0 and DEFAULTS["max_retry_after"] == 120.0
    assert DEFAULTS["retry_mode"] == "standard"
    assert retries.BASE_DELAY == 0.5 and retries.MAX_BACKOFF == 20.0
    assert retries.RETRYABLE_STATUSES == {429, 500, 502, 503, 504}
    assert retries.NOT_PROCESSED_STATUSES == {429, 503}
    policy = retries.RetryPolicy()
    assert all(0 <= policy.backoff(n) <= min(20.0, 0.5 * 2 ** n) for n in range(1, 12) for _ in range(20))
    assert corra.__version__ == "1.0.0"


def test_account_endpoint_and_organisation_from_the_environment(make_client, mock, monkeypatch):
    monkeypatch.setenv("CORRA_ENDPOINT_URL_ACCOUNT", "https://id.private.example/oauth2/token")
    monkeypatch.setenv("CORRA_ORGANISATION_ID", "11111111-2222-4333-8444-555555555555")
    db = make_client("dbaas")
    assert db.meta.token_url == "https://id.private.example/oauth2/token"
    assert db.meta.config.organisation_id == "11111111-2222-4333-8444-555555555555"
    assert db.meta.config.sources["token_url"] == "env:CORRA_ENDPOINT_URL_ACCOUNT"
    monkeypatch.delenv("CORRA_ENDPOINT_URL_ACCOUNT")
    monkeypatch.setenv("CORRA_TOKEN_URL", "https://old.example/oauth2/token")  # renamed, no alias
    corra.DEFAULT_SESSION = None  # a session reads the environment once
    assert make_client("dbaas").meta.token_url == "https://dev-id.corra.timefiber.co/oauth2/token"


# ── sealed password delivery ────────────────────────────────────────────────────────────────

BIND = "reveal:tenants/t/databases/d1/app@v3"


def deliver_route(mock, answer):
    return mock.post(f"{DB}/v1/databases/d1/users/app/credential-delivery").mock(side_effect=answer)


def sealed_answer(plaintext=b"Example-Pa55word-not-real", bind=BIND, answer_bind=None, tamper=None, key=None):
    from tests.sealing import seal

    def answer(request):
        body = json.loads(request.content)
        jwk = key or body["recipient_key"]
        token = seal(jwk, plaintext, bind)
        if tamper:
            token = tamper(token)
        return httpx.Response(200, json={"username": "app", "sealed": token, "corra_bind": answer_bind or bind,
                                         "credential_version": 3, "delivered_at": "2026-12-16T00:00:00Z",
                                         "audit_event_id": "a1"})
    return answer


def test_sealed_delivery_round_trip(make_client, mock):
    route = deliver_route(mock, sealed_answer())
    delivered = make_client("dbaas").deliver_database_user_credential_password(
        database_id="d1", username="app", purpose="Nightly reporting job")
    assert delivered.password.get_secret_value() == "Example-Pa55word-not-real"
    assert "Pa55word" not in repr(delivered) and "Pa55word" not in f"{delivered.password}"
    assert delivered.credential_version == 3 and not delivered.approval_required
    assert delivered.response.sealed == "**********"
    sent = json.loads(route.calls[0].request.content)
    assert sent["purpose"] == "Nightly reporting job"
    jwk = sent["recipient_key"]
    assert (jwk["kty"], jwk["crv"], jwk["alg"], jwk["use"]) == ("EC", "P-256", "ECDH-ES+A256KW", "enc")
    assert "d" not in jwk and len(jwk["x"]) == 43 and len(jwk["y"]) == 43 and len(jwk["kid"]) <= 128
    assert "Idempotency-Key" in route.calls[0].request.headers
    with pytest.raises(TypeError):
        pickle.dumps(delivered.password)


def test_sealed_delivery_uses_a_fresh_key_per_call(make_client, mock):
    route = deliver_route(mock, sealed_answer())
    db = make_client("dbaas")
    for _ in range(2):
        db.deliver_database_user_credential_password(database_id="d1", username="app", purpose="Nightly job")
    keys = [json.loads(c.request.content)["recipient_key"]["x"] for c in route.calls]
    assert keys[0] != keys[1]


def _flip(part_index):
    def tamper(token):
        parts = token.split(".")
        from tests.sealing import b64d, b64e

        raw = bytearray(b64d(parts[part_index]))
        raw[0] ^= 1
        parts[part_index] = b64e(bytes(raw))
        return ".".join(parts)
    return tamper


@pytest.mark.parametrize("case,kwargs,reason", [
    ("bind mismatch", {"answer_bind": "reveal:tenants/t/databases/OTHER/app@v3"}, "corra_bind"),
    ("bad tag", {"tamper": _flip(4)}, "authentication tag"),
    ("changed ciphertext", {"tamper": _flip(3)}, "authentication tag"),
    ("changed wrapped key", {"tamper": _flip(1)}, "unwrap"),
    ("not a JWE", {"tamper": lambda t: t.rsplit(".", 1)[0]}, "5 parts"),
])
def test_sealed_delivery_refuses_tampering(make_client, mock, case, kwargs, reason):
    from corra.sealed import SealedSecretError

    deliver_route(mock, sealed_answer(**kwargs))
    with pytest.raises(SealedSecretError, match=reason):
        make_client("dbaas").deliver_database_user_credential_password(
            database_id="d1", username="app", purpose="Nightly reporting job")


def test_sealed_delivery_refuses_a_jwe_for_another_key(make_client, mock):
    from cryptography.hazmat.primitives.asymmetric import ec

    from corra.sealed import SealedSecretError
    from tests.sealing import b64e

    other = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    jwk = {"kty": "EC", "crv": "P-256", "x": b64e(other.x.to_bytes(32, "big")), "y": b64e(other.y.to_bytes(32, "big"))}
    deliver_route(mock, sealed_answer(key=jwk))
    with pytest.raises(SealedSecretError, match="unwrap"):
        make_client("dbaas").deliver_database_user_credential_password(
            database_id="d1", username="app", purpose="Nightly reporting job")


def test_opens_a_jwe_made_by_go_jose():
    """Interoperability with the real producer (tf-corra-dbaas-api uses go-jose v4)."""
    import base64

    from cryptography.hazmat.primitives.asymmetric import ec

    from corra.sealed import SealedSecretError, open_compact_jwe

    fixture = json.loads((FIXTURES / "sealed-go-jose.json").read_text())
    d = fixture["private_jwk"]["d"]
    key = ec.derive_private_key(int.from_bytes(base64.urlsafe_b64decode(d + "=" * (-len(d) % 4)), "big"),
                                ec.SECP256R1())
    plaintext, header = open_compact_jwe(fixture["compact"], key, expected_bind=fixture["corra_bind"],
                                         expected_kid=fixture["private_jwk"]["kid"])
    assert plaintext.decode() == fixture["plaintext"] and header["corra_bind"] == fixture["corra_bind"]
    with pytest.raises(SealedSecretError, match="corra_bind"):
        open_compact_jwe(fixture["compact"], key, expected_bind="reveal:other@v1")
    with pytest.raises(SealedSecretError, match="kid"):
        open_compact_jwe(fixture["compact"], key, expected_bind=fixture["corra_bind"], expected_kid="another")


def test_sealed_delivery_approval_required(make_client, mock):
    deliver_route(mock, lambda r: httpx.Response(202, json={
        "status": "pending_approval", "resource": {"type": "database_user", "id": "app"},
        "approval_request": {"id": "apr-1", "status": "pending"}}))
    delivered = make_client("dbaas").deliver_database_user_credential_password(
        database_id="d1", username="app", purpose="Nightly reporting job")
    assert delivered.approval_required and delivered.approval_id == "apr-1" and delivered.password is None


def test_sealed_delivery_already_retrieved(make_client, mock):
    deliver_route(mock, lambda r: httpx.Response(410, json={
        "type": "x", "title": "Gone", "status": 410, "code": "secret_already_retrieved",
        "detail": "This credential version was delivered already."}))
    db = make_client("dbaas")
    with pytest.raises(db.exceptions.SecretAlreadyRetrievedError) as info:
        db.deliver_database_user_credential_password(database_id="d1", username="app", purpose="Nightly job")
    assert isinstance(info.value, corra.exceptions.ResourceNotFoundError)


def test_sealed_delivery_without_cryptography_names_the_extra(make_client, mock, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_crypto(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    route = deliver_route(mock, sealed_answer())
    monkeypatch.setattr(builtins, "__import__", no_crypto)
    from corra.sealed import MissingDependencyError

    with pytest.raises(MissingDependencyError, match=r'pip install "corra\[crypto\]"'):
        make_client("dbaas").deliver_database_user_credential_password(
            database_id="d1", username="app", purpose="Nightly reporting job")
    assert route.call_count == 0  # refused before anything is sent
