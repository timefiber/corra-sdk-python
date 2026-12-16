"""The client's request, auth, retry and error behaviour (Data Warehouse used as the example)."""
from __future__ import annotations

import base64
import json
import threading
import uuid
from urllib.parse import unquote

import httpx
import pytest

import corra
from corra.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    InvalidClientError,
    InvalidTargetError,
    OperationNotAvailableError,
    ParamValidationError,
    ResourceNotFoundError,
    ThrottlingError,
    ValidationError,
)
from tests.conftest import ENDPOINTS, KEY_ID, ORG, SECRET, TOKEN_URL

DW = ENDPOINTS["datawarehouse"]

UPLOAD = {
    "upload_id": "upl_01JF3Q8Y5N2W0R7T6V4X9Z1B3C", "folder": "loans-daily", "file_name": "loans.csv",
    "status": "uploading", "size_bytes": 10, "part_size_bytes": 8388608, "parts_total": 1, "parts_received": 0,
    "created_at": "2026-12-16T00:00:00Z", "expires_at": "2026-12-17T00:00:00Z",
    "load": {"status": "none"},
}


def envelope(code, message="nope", details=None, status=400, headers=None):
    return httpx.Response(status, json={"error": {"code": code, "message": message, "details": details or {},
                                                  "correlation_id": "req-body-1"}},
                          headers={"X-Request-Id": "req-123", **(headers or {})})


def test_token_request_is_client_credentials_with_basic_auth(make_client, mock):
    route = mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={
        "access_key_id": KEY_ID, "organisation_id": ORG, "environment": "production", "workspace_id": "w1",
        "folders": ["loans-daily"], "permissions": ["console.files.upload"]})
    dw = make_client("datawarehouse")
    identity = dw.get_caller_identity()
    assert identity.folders == ["loans-daily"]
    token_call = mock.calls[0].request
    assert token_call.url == TOKEN_URL
    assert token_call.content == b"grant_type=client_credentials&resource=urn%3Acorra%3Aapi%3Adatawarehouse"
    scheme, value = token_call.headers["Authorization"].split(" ")
    assert scheme == "Basic"
    user, _, password = base64.b64decode(value).decode().partition(":")
    assert (unquote(user), unquote(password)) == (KEY_ID, SECRET)
    api_call = route.calls[0].request
    assert api_call.headers["Authorization"].startswith("Bearer ey")
    assert api_call.headers["User-Agent"].startswith(f"corra-sdk-python/{corra.__version__} Python/")
    assert identity.response_metadata.http_status == 200


def test_secret_with_reserved_characters_is_form_urlencoded(make_client, mock):
    mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={})
    secret = "a:b/c+d%e" + "x" * 31
    dw = make_client("datawarehouse", secret_access_key=secret)
    dw.get_caller_identity()
    value = mock.calls[0].request.headers["Authorization"].split(" ")[1]
    raw_user, _, raw_password = base64.b64decode(value).decode().partition(":")
    assert ":" not in raw_password and "/" not in raw_password
    assert unquote(raw_password) == secret


def test_token_is_cached_and_shared_across_clients(make_client, mock):
    mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={})
    a = make_client("datawarehouse")
    b = make_client("datawarehouse")
    for _ in range(3):
        a.get_caller_identity()
        b.get_caller_identity()
    assert mock.token_requests["n"] == 1


def test_token_renewed_when_less_than_60_seconds_left(make_client, mock, sleeper):
    mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={})
    dw = make_client("datawarehouse")
    dw.get_caller_identity()
    sleeper.now += 900 - 61
    dw.get_caller_identity()
    assert mock.token_requests["n"] == 1
    sleeper.now += 2
    dw.get_caller_identity()
    assert mock.token_requests["n"] == 2


def test_one_token_request_for_many_threads(make_client, mock):
    mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={})
    dw = make_client("datawarehouse")
    errors = []

    def run():
        try:
            dw.get_caller_identity()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert mock.token_requests["n"] == 1


def test_401_token_expired_renews_and_retries_once(make_client, mock):
    responses = iter([envelope("TOKEN_EXPIRED", status=401), httpx.Response(200, json=UPLOAD)])
    route = mock.get(f"{DW}/dw/v1/uploads/upl_1").mock(side_effect=lambda r: next(responses))
    dw = make_client("datawarehouse")
    assert dw.get_upload(upload_id="upl_1").upload_id == UPLOAD["upload_id"]
    assert route.call_count == 2
    assert mock.token_requests["n"] == 2
    first, second = (c.request.headers["Authorization"] for c in route.calls)
    assert first != second


def test_401_twice_raises_authentication_error(make_client, mock):
    mock.get(f"{DW}/dw/v1/uploads/upl_1").mock(return_value=envelope("TOKEN_INVALID", status=401))
    dw = make_client("datawarehouse")
    with pytest.raises(ClientError) as info:
        dw.get_upload(upload_id="upl_1")
    assert info.value.code == "TOKEN_INVALID"
    assert isinstance(info.value, corra.exceptions.AuthenticationError)


def test_token_endpoint_invalid_client(make_client, mock):
    mock.post(TOKEN_URL).respond(401, json={"error": "invalid_client", "error_description": "Unknown key."})
    dw = make_client("datawarehouse")
    with pytest.raises(InvalidClientError) as info:
        dw.get_caller_identity()
    assert info.value.code == "invalid_client"
    assert SECRET not in str(info.value)


def test_token_endpoint_invalid_target(make_client, mock):
    mock.post(TOKEN_URL).respond(400, json={"error": "invalid_target", "error_description": "No roles."})
    with pytest.raises(InvalidTargetError):
        make_client("datawarehouse").get_caller_identity()


def test_token_endpoint_throttling_is_retried(make_client, mock, sleeper, token_claims):
    from tests.conftest import make_jwt

    answers = iter([httpx.Response(429, headers={"Retry-After": "2"}, json={"error": "rate_limited"}),
                    httpx.Response(200, json={"access_token": make_jwt(token_claims), "expires_in": 900})])
    mock.post(TOKEN_URL).mock(side_effect=lambda r: next(answers))
    mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={})
    make_client("datawarehouse").get_caller_identity()
    assert sleeper.calls and sleeper.calls[0] >= 2


def test_path_parameters_are_escaped(make_client, mock):
    route = mock.get(url__regex=rf"{DW}/dw/v1/uploads/.*").respond(200, json=UPLOAD)
    make_client("datawarehouse").get_upload(upload_id="../../admin?x=1")
    assert route.calls[0].request.url.raw_path == b"/api/public/dw/v1/uploads/..%2F..%2Fadmin%3Fx%3D1"


def test_post_sends_json_body_and_idempotency_key_reused_on_retry(make_client, mock, sleeper):
    answers = iter([envelope("DOWNSTREAM_UNAVAILABLE", status=503, headers={"Retry-After": "1"}),
                    httpx.Response(201, json=UPLOAD, headers={"Idempotency-Replayed": "true"})])
    route = mock.post(f"{DW}/dw/v1/uploads").mock(side_effect=lambda r: next(answers))
    dw = make_client("datawarehouse")
    upload = dw.create_upload(folder="loans-daily", file_name="loans.csv", size_bytes=10)
    assert upload.response_metadata.idempotency_replayed is True
    bodies = [json.loads(c.request.content) for c in route.calls]
    assert bodies[0] == {"folder": "loans-daily", "file_name": "loans.csv", "size_bytes": 10}
    keys = {c.request.headers["Idempotency-Key"] for c in route.calls}
    assert len(keys) == 1 and len(next(iter(keys))) == 36
    assert sleeper.calls[0] >= 1


def test_explicit_idempotency_key(make_client, mock):
    route = mock.post(f"{DW}/dw/v1/uploads").respond(201, json=UPLOAD)
    make_client("datawarehouse").create_upload(folder="f", file_name="a.csv", size_bytes=1,
                                               idempotency_key="nightly-2026-12-16")
    assert route.calls[0].request.headers["Idempotency-Key"] == "nightly-2026-12-16"


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retryable_statuses(make_client, mock, sleeper, status):
    answers = iter([envelope("X", status=status), httpx.Response(200, json=UPLOAD)])
    route = mock.get(f"{DW}/dw/v1/uploads/u").mock(side_effect=lambda r: next(answers))
    make_client("datawarehouse").get_upload(upload_id="u")
    assert route.call_count == 2


@pytest.mark.parametrize("status,code", [(400, "VALIDATION_FAILED"), (403, "FOLDER_NOT_PERMITTED"),
                                         (404, "NOT_FOUND"), (409, "UPLOAD_NOT_OPEN")])
def test_other_4xx_not_retried(make_client, mock, status, code):
    route = mock.get(f"{DW}/dw/v1/uploads/u").mock(return_value=envelope(code, status=status))
    with pytest.raises(ClientError):
        make_client("datawarehouse").get_upload(upload_id="u")
    assert route.call_count == 1


def test_gives_up_after_max_attempts(make_client, mock, sleeper):
    route = mock.get(f"{DW}/dw/v1/uploads/u").mock(return_value=envelope("RATE_LIMITED", status=429))
    dw = make_client("datawarehouse", config=corra.Config(retries={"max_attempts": 3}))
    with pytest.raises(ThrottlingError) as info:
        dw.get_upload(upload_id="u")
    assert route.call_count == 3
    assert len(sleeper.calls) == 2
    assert info.value.code == "RATE_LIMITED"
    assert isinstance(info.value, dw.exceptions.RateLimitedError)


def test_retry_after_longer_than_limit_is_not_waited(make_client, mock, sleeper):
    route = mock.get(f"{DW}/dw/v1/uploads/u").mock(
        return_value=envelope("RATE_LIMITED", status=429, headers={"Retry-After": "3600"}))
    with pytest.raises(ThrottlingError) as info:
        make_client("datawarehouse").get_upload(upload_id="u")
    assert route.call_count == 1 and not sleeper.calls
    assert info.value.retry_after == 3600


def test_backoff_grows_and_respects_retry_after(make_client, mock, sleeper):
    mock.get(f"{DW}/dw/v1/uploads/u").mock(return_value=envelope("X", status=500))
    with pytest.raises(ClientError):
        make_client("datawarehouse").get_upload(upload_id="u")
    assert len(sleeper.calls) == 4
    for i, wait in enumerate(sleeper.calls, start=1):
        assert 0 <= wait <= min(20, 0.5 * 2 ** i)


def test_connection_errors_retried_then_raised(make_client, mock, sleeper):
    route = mock.get(f"{DW}/dw/v1/uploads/u").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(EndpointConnectionError):
        make_client("datawarehouse").get_upload(upload_id="u")
    assert route.call_count == 5


def test_connect_timeout(make_client, mock, sleeper):
    mock.get(f"{DW}/dw/v1/uploads/u").mock(side_effect=httpx.ConnectTimeout("slow"))
    with pytest.raises(ConnectTimeoutError):
        make_client("datawarehouse").get_upload(upload_id="u")


def test_error_fields_and_request_id(make_client, mock):
    mock.post(f"{DW}/dw/v1/uploads").mock(return_value=envelope(
        "VALIDATION_FAILED", "A file of that name is already in the folder.",
        {"fields": {"file_name": "already in the folder"}}, status=422))
    dw = make_client("datawarehouse")
    with pytest.raises(dw.exceptions.ValidationFailedError) as info:
        dw.create_upload(folder="f", file_name="a.csv", size_bytes=1)
    err = info.value
    assert err.code == "VALIDATION_FAILED"
    assert err.details == {"fields": {"file_name": "already in the folder"}}
    assert err.request_id == "req-123"
    assert err.http_status == 422
    assert err.operation_name == "CreateUpload"
    assert isinstance(err, ValidationError)
    assert "req-123" in str(err) and "VALIDATION_FAILED" in str(err)


def test_folder_not_permitted_class(make_client, mock):
    mock.post(f"{DW}/dw/v1/uploads").mock(return_value=envelope("FOLDER_NOT_PERMITTED", status=403))
    dw = make_client("datawarehouse")
    with pytest.raises(dw.exceptions.FolderNotPermittedError) as info:
        dw.create_upload(folder="f", file_name="a.csv", size_bytes=1)
    assert isinstance(info.value, corra.exceptions.AccessDeniedError)


def test_unknown_error_code_gets_a_class_by_status(make_client, mock):
    mock.get(f"{DW}/dw/v1/uploads/u").mock(return_value=envelope("BRAND_NEW_CODE", status=404))
    dw = make_client("datawarehouse")
    with pytest.raises(ResourceNotFoundError) as info:
        dw.get_upload(upload_id="u")
    assert type(info.value).__name__ == "BrandNewCodeError"
    assert dw.exceptions.from_code("BRAND_NEW_CODE") is type(info.value)


def test_non_json_error_body(make_client, mock):
    mock.get(f"{DW}/dw/v1/uploads/u").respond(502, text="<html>Bad gateway</html>",
                                              headers={"Content-Type": "text/html"})
    with pytest.raises(ClientError) as info:
        make_client("datawarehouse", config=corra.Config(retries={"max_attempts": 1})).get_upload(upload_id="u")
    assert info.value.code == "BAD_GATEWAY"


def test_param_validation(make_client):
    dw = make_client("datawarehouse")
    with pytest.raises(ParamValidationError) as info:
        dw._make_api_call("CreateUpload", {"folder": "f", "size_bytes": "10", "bogus": 1})
    report = str(info.value)
    assert "Missing required parameter 'file_name'" in report
    assert "Invalid type for parameter 'size_bytes'" in report
    assert "Unknown parameter 'bogus'" in report
    with pytest.raises(TypeError):
        dw.create_upload(folder="f")  # the generated method's own signature


def test_upload_part_binary_and_sha256_computed(make_client, mock):
    import hashlib

    route = mock.put(f"{DW}/dw/v1/uploads/u/parts/1").respond(200, json={
        "upload_id": "u", "part_number": 1, "size_bytes": 3, "sha256": "x", "parts_received": 1})
    make_client("datawarehouse").upload_part(upload_id="u", part_number=1, body=b"a,b")
    req = route.calls[0].request
    assert req.content == b"a,b"
    assert req.headers["Content-Type"] == "application/octet-stream"
    assert req.headers["x-corra-content-sha256"] == hashlib.sha256(b"a,b").hexdigest()


def test_list_query_parameters(make_client, mock):
    route = mock.get(f"{DW}/dw/v1/uploads").respond(200, json={"items": [UPLOAD], "next_token": None})
    page = make_client("datawarehouse").list_uploads(folder="loans-daily", status="uploaded", max_results=10)
    q = dict(route.calls[0].request.url.params)
    assert q == {"folder": "loans-daily", "status": "uploaded", "max_results": "10"}
    assert page.items[0].load.status == "none"
    assert type(page.items[0]).__name__ == "Upload"


def test_response_objects_attribute_and_key_access(make_client, mock):
    body = dict(UPLOAD, brand_new_field={"nested": 1})
    mock.get(f"{DW}/dw/v1/uploads/u").respond(200, json=body)
    upload = make_client("datawarehouse").get_upload(upload_id="u")
    assert upload.file_name == upload["file_name"] == "loans.csv"
    assert upload.load.status == upload["load"]["status"]
    assert upload.completed_at is None  # a declared field not in the answer
    assert upload.brand_new_field.nested == 1  # kept although the SDK does not know it
    assert upload.to_dict() == body
    with pytest.raises(AttributeError):
        upload.not_a_field  # noqa: B018
    assert json.loads(json.dumps(upload.to_dict())) == body


def test_planned_operations_raise_until_enabled(make_client, mock, planned_config):
    # Intelligence ListWorkspaces is still planned: refused before any network call.
    ai = make_client("intelligence")
    route = mock.get(f"{ENDPOINTS['intelligence']}/auth/workspaces").respond(
        200, json={"items": [], "next_token": None})
    with pytest.raises(OperationNotAvailableError) as info:
        ai.list_workspaces()
    assert "planned" in str(info.value)
    assert mock.token_requests["n"] == 0 and route.call_count == 0
    assert corra.exceptions.NotYetAvailableError is OperationNotAvailableError
    make_client("intelligence", config=planned_config).list_workspaces()
    assert route.call_count == 1


def test_formerly_planned_operations_now_send(make_client, mock):
    # Planned in the earlier contracts, available in the final ones: no switch needed.
    dbs = mock.get(f"{ENDPOINTS['dbaas']}/v1/databases").respond(
        200, json={"items": [], "page": {"next_cursor": None, "limit": 25}})
    make_client("dbaas").list_databases()
    dashboards = mock.get(f"{ENDPOINTS['intelligence']}/dashboards").respond(
        200, json={"items": [], "next_token": None})
    make_client("intelligence").list_dashboards()
    assert dbs.call_count == 1 and dashboards.call_count == 1


def test_planned_operations_enabled_by_environment(make_client, mock, monkeypatch):
    monkeypatch.setenv("CORRA_ENABLE_PLANNED_OPERATIONS", "true")
    route = mock.get(f"{ENDPOINTS['intelligence']}/auth/workspaces").respond(200, json={"items": []})
    make_client("intelligence").list_workspaces()
    assert route.call_count == 1


@pytest.mark.parametrize("service,path,body", [
    ("intelligence", "/caller-identity", {"organisation_id": "o1", "principal_type": "access_key",
                                          "principal_id": "p1", "access_key_id": KEY_ID, "workspace_id": "w1",
                                          "roles": ["analyst"], "permissions": ["ai.use"], "expires_at": None}),
    ("datawarehouse", "/dw/v1/caller-identity", {"principal_type": "access_key", "access_key_id": KEY_ID,
                                                 "organisation_id": "o1", "environment": "production",
                                                 "workspace_id": "w1", "roles": ["file_uploader"], "folders": [],
                                                 "permissions": [], "expires_at": None, "token_expires_at": None}),
    ("dbaas", "/v1/caller-identity", {"organisation_id": "o1", "principal_type": "access_key",
                                      "principal_id": "p1", "access_key_id": KEY_ID, "roles": ["dba"],
                                      "permissions": ["database.read"]}),
])
def test_get_caller_identity_on_every_product(make_client, mock, service, path, body):
    route = mock.get(f"{ENDPOINTS[service]}{path}").respond(200, json=body)
    me = make_client(service).get_caller_identity()
    assert route.call_count == 1
    assert type(me).__name__ == "CallerIdentity" and me.access_key_id == KEY_ID and me.roles
    assert me.to_dict() == body


def test_intelligence_auth_me_is_get_current_principal(make_client, mock):
    route = mock.get(f"{ENDPOINTS['intelligence']}/auth/me").respond(200, json={})
    make_client("intelligence").get_current_principal()
    assert route.call_count == 1


def test_dbaas_organisation_header_from_token_or_config(make_client, mock, planned_config):
    route = mock.get(f"{ENDPOINTS['dbaas']}/v1/capabilities").respond(200, json={})
    make_client("dbaas", config=planned_config).get_capabilities()
    assert route.calls[0].request.headers["Corra-Organisation"] == ORG
    cfg = planned_config.merge(corra.Config(organisation_id="11111111-2222-4333-8444-555555555555"))
    make_client("dbaas", config=cfg).get_capabilities()
    assert route.calls[1].request.headers["Corra-Organisation"] == "11111111-2222-4333-8444-555555555555"
    make_client("dbaas", config=planned_config).get_capabilities(organisation_id="o-explicit")
    assert route.calls[2].request.headers["Corra-Organisation"] == "o-explicit"


def test_dbaas_problem_details_error(make_client, mock, planned_config):
    mock.get(f"{ENDPOINTS['dbaas']}/v1/databases/d1").respond(
        404, json={"type": "urn:corra:dbaas:problem:not_found", "title": "Not found", "status": 404,
                   "code": "not_found", "detail": "No such database.", "request_id": "rid-9", "retryable": False},
        headers={"Content-Type": "application/problem+json", "Corra-Request-Id": "rid-9"})
    db = make_client("dbaas", config=planned_config)
    with pytest.raises(db.exceptions.NotFoundError) as info:
        db.get_database(database_id="d1")
    assert info.value.code == "not_found"
    assert info.value.request_id == "rid-9"
    assert info.value.message == "No such database."
    assert info.value.details["retryable"] is False
    assert isinstance(info.value, ResourceNotFoundError)


def test_dbaas_justification_is_percent_encoded(make_client, mock, planned_config):
    route = mock.post(f"{ENDPOINTS['dbaas']}/v1/databases/d1/scale").respond(
        202, json={"status": "started", "resource": {"type": "database", "id": "d1"}})
    db = make_client("dbaas", config=planned_config)
    db.scale_database(database_id="d1", justification="Month-end load: naïra & cedi")
    header = route.calls[0].request.headers["Corra-Justification"]
    assert header == "Month-end%20load%3A%20na%C3%AFra%20%26%20cedi"


def test_intelligence_fastapi_validation_and_ip_throttle(make_client, mock, planned_config, sleeper):
    base = ENDPOINTS["intelligence"]
    mock.post(f"{base}/ai/chat").respond(422, json={"detail": [{"loc": ["body", "message"], "msg": "required",
                                                                "type": "missing"}]},
                                         headers={"X-Request-ID": "r-1"})
    ai = make_client("intelligence", config=planned_config)
    with pytest.raises(ValidationError) as info:
        ai.ask_insights_agent(message="x")
    assert info.value.code == "REQUEST_VALIDATION_FAILED"
    assert info.value.details["errors"][0]["loc"] == ["body", "message"]
    assert info.value.request_id == "r-1"
    mock.get(f"{base}/dashboards").respond(429, json={"error": "Rate limit exceeded: 100 per 1 minute"})
    with pytest.raises(ThrottlingError) as info2:
        ai.list_dashboards()
    assert info2.value.code == "RATE_LIMITED"


def test_non_idempotent_change_not_retried_after_it_may_have_arrived(make_client, mock, sleeper):
    base = ENDPOINTS["intelligence"]
    # UpdateScheduledAnalysis (PATCH, no Idempotency-Key, not x-corra-idempotent).
    route = mock.patch(f"{base}/ai/schedules/s1").mock(return_value=httpx.Response(500, json={"error": {
        "code": "INTERNAL_SERVER_ERROR", "message": "x", "details": {}}}))
    ai = make_client("intelligence")
    with pytest.raises(ClientError):
        ai.update_scheduled_analysis(schedule_id="s1", version=1, name="Weekly")
    assert route.call_count == 1
    route2 = mock.patch(f"{base}/ai/schedules/s2").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(corra.exceptions.ReadTimeoutError):
        ai.update_scheduled_analysis(schedule_id="s2", version=1, name="Weekly")
    assert route2.call_count == 1
    # ... but a 503 or a refused connection never reached Corra: retried.
    route3 = mock.patch(f"{base}/ai/schedules/s3").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(EndpointConnectionError):
        ai.update_scheduled_analysis(schedule_id="s3", version=1, name="Weekly")
    assert route3.call_count == 5


def test_creates_with_an_idempotency_key_retry_with_the_same_key(make_client, mock, sleeper):
    route = mock.post(f"{ENDPOINTS['intelligence']}/ai/chat").mock(side_effect=[
        httpx.Response(500, json={"error": {"code": "INTERNAL_ERROR", "message": "x", "details": {}}}),
        httpx.ReadTimeout("slow"),
        httpx.Response(201, json={"chat_id": "c"}, headers={"Idempotency-Replayed": "true"})])
    answer = make_client("intelligence").ask_insights_agent(message="What were sales last month?")
    keys = {call.request.headers["Idempotency-Key"] for call in route.calls}
    assert route.call_count == 3 and len(keys) == 1
    assert uuid.UUID(keys.pop()).version == 4
    assert answer.response_metadata.idempotency_replayed is True


def test_x_corra_idempotent_post_is_retried_like_a_read(make_client, mock, sleeper):
    route = mock.post(f"{ENDPOINTS['intelligence']}/ai/schedules/preview").mock(side_effect=[
        httpx.ReadTimeout("slow"), httpx.Response(502), httpx.Response(200, json={"occurrences": []})])
    make_client("intelligence").preview_schedule(recurrence={"frequency": "daily", "time": "07:00"}, timezone="UTC")
    assert route.call_count == 3
    assert "Idempotency-Key" not in route.calls[0].request.headers


@pytest.mark.parametrize("operation", ["QuotePrice", "PlanDatabase", "PlanRestore", "PlanBackupPolicyChange"])
def test_dbaas_read_only_posts_are_marked_idempotent(operation):
    # The DBaaS contract marks its key-less read POSTs x-corra-idempotent (contractfix): retried like a read.
    import json as _json
    from pathlib import Path as _Path
    model = _json.loads((_Path(corra.__file__).parent / "data/dbaas/2026-12-16/service-1.json").read_text())
    assert model["operations"][operation].get("idempotent") is True, model["operations"][operation]


def test_dbaas_quote_price_is_retried_like_a_read(make_client, mock, sleeper):
    route = mock.post(f"{ENDPOINTS['dbaas']}/v1/pricing/quote").mock(side_effect=[
        httpx.ReadTimeout("slow"), httpx.Response(200, json={"items": []})])
    make_client("dbaas").quote_price(configurations=[{"engine": "postgresql"}])
    assert route.call_count == 2
    assert "Idempotency-Key" not in route.calls[0].request.headers


@pytest.mark.parametrize("service,code", [("datawarehouse", "IDEMPOTENCY_KEY_IN_USE"),
                                          ("dbaas", "idempotency_request_in_progress")])
def test_idempotency_key_in_use_is_retried_with_the_same_key(make_client, mock, sleeper, service, code):
    if service == "dbaas":
        url = f"{ENDPOINTS['dbaas']}/v1/databases/d1/backups"
        busy = httpx.Response(409, json={"type": "about:blank", "title": "In progress", "status": 409, "code": code,
                                         "retry_after_seconds": 2}, headers={"Content-Type": "application/problem+json"})
        done = httpx.Response(202, json={"status": "started", "resource": {"type": "backup", "id": "b1"}})
        call = lambda c: c.create_backup(database_id="d1")  # noqa: E731
    else:
        url = f"{ENDPOINTS['datawarehouse']}/dw/v1/pipelines/p1/runs"
        busy = httpx.Response(409, json={"error": {"code": code, "message": "Still running.", "details": {}}},
                              headers={"Retry-After": "2"})
        done = httpx.Response(202, json={"operation_id": "op1", "kind": "trigger", "state": "accepted",
                                         "created_at": "2026-12-16T00:00:00Z"})
        call = lambda c: c.start_pipeline_run(pipeline_id="p1")  # noqa: E731
    route = mock.post(url).mock(side_effect=[busy, done])
    call(make_client(service))
    assert route.call_count == 2
    assert len({c.request.headers["Idempotency-Key"] for c in route.calls}) == 1
    assert sleeper.calls and min(sleeper.calls) >= 2


def test_credits_header_exposed(make_client, mock, planned_config):
    mock.post(f"{ENDPOINTS['intelligence']}/ai/chat").respond(201, json={"chat_id": "c"},
                                                               headers={"X-Corra-Credits-Charged": "2.5"})
    answer = make_client("intelligence", config=planned_config).ask_insights_agent(message="hi")
    assert answer.response_metadata.credits_charged == "2.5"


def test_bare_array_answer_is_a_list(make_client, mock, planned_config):
    mock.get(f"{ENDPOINTS['intelligence']}/ai/chats").respond(200, json=[{"id": "1"}, {"id": "2"}])
    chats = make_client("intelligence", config=planned_config).list_conversations()
    assert [c.id for c in chats] == ["1", "2"]
    assert chats.response_metadata.http_status == 200


def test_text_answer(make_client, mock, planned_config):
    pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    mock.get(f"{ENDPOINTS['dbaas']}/v1/databases/d1/ca-certificate").respond(
        200, text=pem, headers={"Content-Type": "application/x-pem-file"})
    cert = make_client("dbaas", config=planned_config).get_database_ca_certificate(database_id="d1")
    assert cert.body == pem


def test_no_content_answer(make_client, mock, planned_config):
    mock.delete(f"{ENDPOINTS['dbaas']}/v1/projects/p1").respond(204)
    result = make_client("dbaas", config=planned_config).delete_project(project_id="p1")
    assert result.response_metadata.http_status == 204 and len(result) == 0


def test_adaptive_mode_slows_down_after_throttling(make_client, mock, sleeper):
    answers = iter([envelope("RATE_LIMITED", status=429)] * 2 + [httpx.Response(200, json=UPLOAD)] * 10)
    mock.get(f"{DW}/dw/v1/uploads/u").mock(side_effect=lambda r: next(answers))
    dw = make_client("datawarehouse", config=corra.Config(retries={"mode": "adaptive"}))
    for _ in range(3):
        dw.get_upload(upload_id="u")
    assert dw._retry.rate_limiter.rate is not None


def test_context_manager_closes(make_client):
    with make_client("datawarehouse") as dw:
        assert dw.meta.region_name == "dev"
    assert dw._http.is_closed


def test_rate_limiter_terminates_on_a_coarse_clock():
    """Float rounding once left 0.99999 tokens and ever-smaller waits that never advanced the clock."""
    from corra.retries import ClientRateLimiter

    now = [1000.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    limiter = ClientRateLimiter(clock=lambda: now[0], sleep=sleep)
    for throttled in (True, True, False, False, False):
        limiter.update(throttled)
        limiter.acquire()
    assert len(waits) < 20 and min(waits) >= 0.001
