"""The developer guide's Python examples (docs/snippets/*.py) run as written.

Corra Data Warehouse examples (and caller-identity) run against the local stand-in over real
HTTP; Corra Intelligence and Corra DBaaS examples run against a mock that answers each operation
with a sample of its contract's answer shape (dbaas-deliver-credential with a password really
sealed to the key the SDK sent). The same files are copied into tf-corra-docs
content/snippets/python/ (scripts/export_snippets.sh).
"""
from __future__ import annotations

import io
import json
import re
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict

import certifi
import httpx
import pytest
import respx

import corra
from corra.model import load_service_model
from tests.conftest import ENDPOINTS, REGION, TOKEN_URL, make_jwt
from tests.conftest import KEY_ID as MOCK_KEY
from tests.conftest import SECRET as MOCK_SECRET
from tests.contract.test_round_trip import sample
from tests.integration.dw_standin import KEY_ID, SECRET, StandIn

SNIPPETS = Path(__file__).resolve().parent.parent / "docs" / "snippets"


def source(name: str) -> str:
    text = (SNIPPETS / f"{name}.py").read_text()
    return text.replace("{{ cfg.default_region }}", REGION)


def run(name: str, namespace: Dict[str, Any]) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(source(name), f"docs/snippets/{name}.py", "exec"), namespace)  # noqa: S102
    return buf.getvalue()


def test_every_python_snippet_is_covered():
    names = {p.stem for p in SNIPPETS.glob("*.py")}
    covered = set(DW_FLOW) | {"errors", "client-explicit", "config-code", "logging-setup"} | set(AI_FLOW) \
        | set(DB_FLOW) | {"mcp-warehouse-python"}
    assert names == covered, names ^ covered


DW_FLOW = ["dw-upload", "dw-wait", "dw-get-upload", "dw-list-folders", "dw-list-uploads", "dw-sources",
           "dw-pipelines", "dw-marts", "caller-identity"]


@pytest.fixture
def standin_env(monkeypatch, tmp_path):
    def start(folders):
        s = StandIn(folders=folders).start()
        monkeypatch.setenv("CORRA_ENDPOINT_URL_DATAWAREHOUSE", f"{s.base}/api/public")
        monkeypatch.setenv("CORRA_ENDPOINT_URL_ACCOUNT", f"{s.base}/oauth2/token")
        monkeypatch.setenv("CORRA_REGION", REGION)
        monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
        monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
        corra.DEFAULT_SESSION = None
        started.append(s)
        return s

    started: list = []
    monkeypatch.chdir(tmp_path)
    (tmp_path / "exports").mkdir()
    (tmp_path / "exports" / "loans-2026-12-16.csv").write_bytes(
        b"loan_id,branch,amount,disbursed_on\n" + b"L000001,Ikoyi,250000.00,2026-12-15\n" * 1000)
    yield start
    for s in started:
        s.stop()


def test_data_warehouse_snippets_against_the_standin(standin_env, monkeypatch):
    standin_env(("loans-daily", "cards-daily"))
    ns: Dict[str, Any] = {}
    out = run("dw-upload", ns)
    assert "Uploaded loans-2026-12-16.csv" in out
    # Waiters poll every few seconds in real use; check quickly here.
    from corra import waiter

    original = waiter.Waiter.wait
    monkeypatch.setattr(waiter.Waiter, "wait", lambda self, **kw: original(self, delay=0.01, **kw))
    assert "loaded, 1000 rows loaded" in run("dw-wait", ns)
    assert "uploaded\nloaded" in run("dw-get-upload", ns)
    out = run("dw-list-folders", ns)
    assert KEY_ID in out and "loans-daily -> Source loans-daily" in out
    assert "loans-2026-12-16.csv loaded" in run("dw-list-uploads", ns)
    out = run("dw-sources", ns)
    assert "src-loans Loans postgres_replica healthy fresh" in out and "42 s behind; 0 rows quarantined" in out
    import time

    monkeypatch.setattr(time, "sleep", lambda seconds: None)  # the snippet polls every 5 s
    out = run("dw-pipelines", ns)
    assert "pl-1 Loan book, daily active" in out and "RUN-00001 succeeded" in out and "build_loan_book" in out
    assert "mart-1 Loan book published v3 pub_loan_book" in run("dw-marts", ns)
    out = run("caller-identity", {})
    assert f"{KEY_ID} org-standin production" in out and "token expires:" in out


def test_dw_wait_snippet_reports_a_held_load(standin_env, monkeypatch):
    s = standin_env(("loans-daily",))
    ns: Dict[str, Any] = {}
    run("dw-upload", ns)
    s.faults.hold_loads = True
    from corra import waiter

    original_wait = waiter.Waiter.wait
    monkeypatch.setattr(waiter.Waiter, "wait", lambda self, **kw: original_wait(self, delay=0.01, **kw))
    out = run("dw-wait", ns)
    assert "Not loaded: reached a failure state (load.status='held'" in out and "Held: its columns changed" in out


def test_errors_snippet_folder_not_permitted(standin_env):
    standin_env(("another-folder",))
    ns: Dict[str, Any] = {"dw": corra.client("datawarehouse")}
    assert "may not upload to that folder" in run("errors", ns)


def test_errors_snippet_reraises_validation(standin_env):
    standin_env(("loans-daily",))
    dw = corra.client("datawarehouse")
    dw.upload_file("exports/loans-2026-12-16.csv", folder="loans-daily")
    buf = io.StringIO()
    with pytest.raises(corra.exceptions.ClientError), redirect_stdout(buf):
        exec(compile(source("errors"), "errors.py", "exec"), {"dw": dw})  # noqa: S102
    assert "VALIDATION_FAILED" in buf.getvalue() and "already in the folder" in buf.getvalue()


def test_client_explicit_and_config_snippets(isolated, monkeypatch):
    creds = isolated / ".corra" / "credentials"
    creds.parent.mkdir(exist_ok=True)
    creds.write_text(f"[uploads]\ncorra_access_key_id = {MOCK_KEY}\ncorra_secret_access_key = {MOCK_SECRET}\n")
    creds.chmod(0o600)
    ns: Dict[str, Any] = {}
    run("client-explicit", ns)
    assert ns["dw"].meta.region_name == REGION and ns["db"].meta.service_name == "dbaas"
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", MOCK_KEY)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", MOCK_SECRET)
    code = source("config-code").replace("/etc/pki/tls/certs/corporate-ca.pem", certifi.where())
    ns = {}
    exec(compile(code, "config-code.py", "exec"), ns)  # noqa: S102
    assert ns["dw"].meta.config.ca_bundle == certifi.where() and ns["ai"].meta.config.max_attempts == 5


def test_logging_snippet():
    import logging

    run("logging-setup", {})
    logger = logging.getLogger("corra")
    assert logger.level == logging.INFO
    for h in list(logger.handlers):
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.NullHandler):
            logger.removeHandler(h)


# ── Corra Intelligence and Corra DBaaS (mocked) ─────────────────────────────────────────────

AI_FLOW = ["intelligence-ask", "intelligence-analysis", "intelligence-dashboards", "intelligence-forecasts",
           "intelligence-reports"]
DB_FLOW = ["dbaas-create", "dbaas-list", "dbaas-manage", "dbaas-users", "dbaas-backups", "dbaas-connect",
           "dbaas-deliver-credential"]


class Mocked:
    """Answers each operation with a contract sample, with per-operation overrides."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router

    def answer(self, service: str, op_name: str, overrides: Dict[str, Any] = None, status: int = None,
               body: Any = None) -> None:
        model = load_service_model(service)
        op = model.operation(op_name)
        if body is None:
            body = sample(model, op.output, "out")
            if isinstance(body, dict):
                body.update(overrides or {})
            elif isinstance(body, list) and overrides:
                body = [dict(body[0], **overrides)]
        pattern = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(op.request_uri))
        code = status or (op.raw["http"]["responseCodes"] or [200])[0]
        route = self.router.route(method=op.http_method,
                                  url__regex=rf"^{re.escape(ENDPOINTS[service])}{pattern}(\?.*)?$")
        if callable(body):
            route.mock(side_effect=body)
        else:
            route.mock(return_value=httpx.Response(code, json=body))
        return route


@pytest.fixture
def mocked(monkeypatch, sleeper):
    monkeypatch.setenv("CORRA_REGION", REGION)
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", MOCK_KEY)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", MOCK_SECRET)
    with respx.mock(assert_all_called=False) as router:
        router.post(TOKEN_URL).respond(200, json={"access_token": make_jwt({"org": "o1"}), "expires_in": 900})
        yield Mocked(router)


def test_intelligence_snippets(mocked):
    m = mocked
    m.answer("intelligence", "AskInsightsAgent", {"title": "Disbursements by branch", "sql": "select 1",
                                                   "message_id": "m1"})
    m.answer("intelligence", "GetAnswerInsights", {"ready": True, "insights": "Ikoyi led.",
                                                    "follow_ups": ["And by product?"]})
    m.answer("intelligence", "StartDashboardAnalysis", {"run_id": "r1", "status": "pending"})
    m.answer("intelligence", "GetAnalysisRun", {"run_id": "r1", "status": "complete", "summary": "Arrears rose.",
                                                 "findings": [{"title": "Arrears up", "summary": "In Lagos"}]})
    m.answer("intelligence", "ListDashboards", {"next_token": None})
    m.answer("intelligence", "GetDashboard")
    m.answer("intelligence", "GetChartData", {"data": [{"branch": "Ikoyi", "amount": 1}]})
    m.answer("intelligence", "ListForecasts")
    m.answer("intelligence", "GetForecast")
    m.answer("intelligence", "CreateScheduledAnalysis", {"schedule_id": "s1", "display_status": "active",
                                                          "next_run_at": "2026-12-21T06:00:00Z"})
    m.answer("intelligence", "RunScheduledAnalysis", {"run": {"run_id": "sr1", "status": "queued"}})
    m.answer("intelligence", "GetScheduledAnalysisRun", {"run_id": "sr1", "run_label": "Run 1", "status": "completed",
                                                          "outcome": "2 material changes"})
    m.answer("intelligence", "ListScheduledAnalysisRuns", {"next_token": None})
    ns: Dict[str, Any] = {}
    out = run("intelligence-ask", ns)
    assert "Disbursements by branch" in out and "Ikoyi led." in out and "- And by product?" in out
    assert "Arrears up: In Lagos" in run("intelligence-analysis", ns)
    assert "rows" in run("intelligence-dashboards", ns)
    assert "2026-12-16 1.5 1.5 1.5" in run("intelligence-forecasts", ns)
    out = run("intelligence-reports", ns)
    assert "s1 active 2026-12-21T06:00:00Z" in out and "Run 1 completed 2 material changes" in out
    for method in ("POST",):
        sent = [c.request for c in m.router.calls if c.request.method == method]
        assert sent and all("Idempotency-Key" in r.headers for r in sent
                            if r.url.path.endswith(("/ai/chat", "/ai/schedules", "/run")))


def test_dbaas_snippets(mocked, monkeypatch):
    m = mocked
    accepted = {"status": "started", "resource": {"type": "database", "id": "d1"},
                "operation": {"id": "op1", "status": "queued"}}
    for op in ("CreateDatabase", "ScaleDatabase", "CreateDatabaseUser", "RotateDatabaseUserCredentials",
               "CreateBackup", "RestoreDatabase"):
        m.answer("dbaas", op, accepted)
    m.answer("dbaas", "GetDatabase", {"id": "d1", "status": "available"})
    m.answer("dbaas", "GetOperation", {"id": "op1", "status": "succeeded"})
    from tests.sealing import seal

    def deliver(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        assert set(sent["recipient_key"]) == {"kty", "crv", "x", "y", "kid", "use", "alg"}
        bind = "reveal:tenants/t/databases/d1/reporting_ro@v2"
        return httpx.Response(200, json={"username": "reporting_ro", "credential_version": 2, "corra_bind": bind,
                                         "sealed": seal(sent["recipient_key"], b"Example-Pa55word-not-real", bind),
                                         "delivered_at": "2026-12-16T00:00:00Z", "audit_event_id": "a1"})

    delivery = m.answer("dbaas", "DeliverDatabaseUserCredential", body=deliver)
    m.answer("dbaas", "ListDatabases", {"page": {"next_cursor": None, "limit": 25}})
    m.answer("dbaas", "ListBackups", {"page": {"next_cursor": None, "limit": 25}})
    m.answer("dbaas", "GetDatabaseConnectionInfo")
    connected = {}

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            return types.SimpleNamespace(fetchone=lambda: ["PostgreSQL 17"])

    def connect(**kw):
        connected.update(kw)
        return FakeConn()

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=connect))
    class Secrets(dict):
        def put(self, name, value):
            self[name] = value

    ns: Dict[str, Any] = {"my_secrets": Secrets({"secret_reference-1": "pw"})}
    assert "available" in run("dbaas-create", ns)
    assert run("dbaas-list", ns).strip()
    run("dbaas-manage", ns)
    run("dbaas-users", ns)
    run("dbaas-backups", ns)
    assert "PostgreSQL 17" in run("dbaas-connect", ns)
    assert connected["sslmode"] == "verify-full" and connected["password"] == "pw"
    out = run("dbaas-deliver-credential", ns)
    assert ns["my_secrets"]["loans-reporting/reporting_ro"] == "Example-Pa55word-not-real"
    assert "reporting_ro version 2 **********" in out and "Pa55word" not in out
    assert delivery.call_count == 1


# ── Corra Warehouse MCP (an in-process Warehouse MCP and authorization server, real sockets) ──

@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_mcp_warehouse_snippet(monkeypatch, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from tests.mcp_fake import CLIENT_ID, FakeWarehouseMcp

    key = ec.generate_private_key(ec.SECP256R1())
    pem = tmp_path / "workload.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    fake = FakeWarehouseMcp(key.public_key()).start()
    try:
        monkeypatch.setenv("CORRA_MCP_WAREHOUSE_URL", fake.mcp_url)
        monkeypatch.setenv("CORRA_MCP_WAREHOUSE_CLIENT_ID", CLIENT_ID)
        monkeypatch.setenv("CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE", str(pem))
        out = run("mcp-warehouse-python", {})
        assert "serving.loan_book metric_only" in out
        assert "{'month': '2026-01-01', 'value': '912804117.50'}" in out and "evidence: call_5" in out
        assert fake.assertions[0]["header"]["alg"] == "ES256"
        fake.budget_reached = True
        assert "Daily budget reached; it resets at 2026-12-16T23:00:00Z" in run("mcp-warehouse-python", {})
    finally:
        fake.stop()
