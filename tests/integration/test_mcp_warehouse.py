"""The MCP add-on end to end over real sockets: the official MCP client with ``WarehouseAuth`` against an
in-process Warehouse MCP (the official server SDK) and its authorization server (tests/mcp_fake.py)."""
from __future__ import annotations

from typing import Any, Iterator, Tuple

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from corra import exceptions as core
from corra.mcp import McpProtocolError, Resource, Tool, warehouse_client
from corra.mcp import exceptions as mcp_errors
from tests.mcp_fake import CLIENT_ID, METRIC, FakeWarehouseMcp

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.filterwarnings("ignore::DeprecationWarning")]

RANGE = {"start": "2026-01-01", "end": "2026-10-31"}


def write_key(path: Any, key: Any) -> str:
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return str(path)


@pytest.fixture
def served(tmp_path) -> Iterator[Tuple[FakeWarehouseMcp, str]]:
    key = ed25519.Ed25519PrivateKey.generate()
    fake = FakeWarehouseMcp(key.public_key()).start()
    try:
        yield fake, write_key(tmp_path / "workload.pem", key)
    finally:
        fake.stop()


async def test_list_datasets_and_query_metric(served):
    fake, key_file = served
    async with warehouse_client(fake.mcp_url, client_id=CLIENT_ID, private_key_file=key_file) as warehouse:
        assert set(await warehouse.list_tool_names()) >= {Tool.LIST_DATASETS, Tool.QUERY_METRIC}
        datasets = await warehouse.list_datasets()
        assert datasets["datasets"][0]["name"] == "serving.loan_book" and datasets["total"] == 1
        result = await warehouse.query_metric(metric_id=METRIC, time_range=RANGE, grain="month")
        assert result["rows"][0] == ["2026-01-01", "912804117.50"] and result["job"]["status"] == "succeeded"
        assert fake.job_polls == 2  # the job was polled until it finished
        catalogue = await warehouse.read_resource(Resource.METRICS)
        assert catalogue["metrics"][0]["grains"] == ["day", "month"]
        messages = await warehouse.get_prompt("metric_trend", metric_id=METRIC, grain="month", start="2026-01-01",
                                              end="2026-10-31")
        assert messages[0]["role"] == "user" and "query_metric" in messages[0]["text"]
    assert len(fake.token_requests) == 1  # one token for every call
    assertion = fake.assertions[0]
    assert assertion["header"] == {"alg": "EdDSA", "typ": "JWT"} and assertion["claims"]["aud"] == fake.origin


async def test_refusals_failures_and_renewal(served):
    fake, key_file = served
    async with warehouse_client(fake.mcp_url, client_id=CLIENT_ID, private_key_file=key_file) as warehouse:
        with pytest.raises(core.AccessDeniedError) as denied:
            await warehouse.query_metric(metric_id="not_in_scope", time_range=RANGE)
        assert denied.value.code == "metric_out_of_scope" and denied.value.details["deny_event_id"] == "dny_2"
        with pytest.raises(core.ServiceUnavailableError, match="DOWNSTREAM_UNAVAILABLE"):
            await warehouse.query_metric(metric_id=METRIC, time_range=RANGE, grain="day")
        with pytest.raises(core.ResourceNotFoundError):
            await warehouse.get_query_job(job_id="job_other")
        with pytest.raises(core.ValidationError) as invalid:
            await warehouse.call_tool(Tool.QUERY_METRIC, {"metric_id": METRIC, "time_range": "last month"})
        assert invalid.value.code == "INVALID_ARGUMENTS"
        with pytest.raises(McpProtocolError):
            await warehouse.read_resource("warehouse://unknown")
        fake.budget_reached = True
        with pytest.raises(core.ThrottlingError) as budget:
            await warehouse.query_metric(metric_id=METRIC, time_range=RANGE)
        assert budget.value.details["budget_resets_at"] == "2026-12-16T23:00:00Z"
        fake.budget_reached = False
        fake.revoke_all()  # the endpoint answers 401: the SDK signs in again and repeats the call
        assert (await warehouse.list_datasets())["total"] == 1
    assert len(fake.token_requests) == 2 and len({a["claims"]["jti"] for a in fake.assertions}) == 2


async def test_sign_in_problems_raise_before_the_session_opens(served, tmp_path):
    fake, key_file = served
    other = write_key(tmp_path / "other.pem", ec.generate_private_key(ec.SECP256R1()))
    with pytest.raises(core.InvalidClientError) as caught:
        async with warehouse_client(fake.mcp_url, client_id=CLIENT_ID, private_key_file=other):
            pass
    assert caught.value.http_status == 401 and caught.value.request_id == "req-token-1"
    fake.token_error = (400, "unauthorized_client", "This workload has not passed its bounded test yet.")
    with pytest.raises(mcp_errors.UnauthorizedClientError) as untested:
        async with warehouse_client(fake.mcp_url, client_id=CLIENT_ID, private_key_file=key_file):
            pass
    assert isinstance(untested.value, core.AccessDeniedError) and "bounded test" in untested.value.message
    fake.token_error = (503, "temporarily_unavailable", "The endpoint is draining.")
    with pytest.raises(core.ServiceUnavailableError) as draining:
        async with warehouse_client(fake.mcp_url, client_id=CLIENT_ID, private_key_file=key_file):
            pass
    assert draining.value.retry_after == 300.0
    with pytest.raises(mcp_errors.McpDiscoveryError):
        async with warehouse_client(fake.origin + "/elsewhere", client_id=CLIENT_ID, private_key_file=key_file):
            pass
